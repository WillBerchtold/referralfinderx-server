"""tools/api_fuzz_links.py, the schema copy one fuzz pass reads: the ticket move gets the account's listed tickets and
queues as examples and as links from GET /teams and GET /tickets."""
import copy
import importlib.util
from pathlib import Path

import pytest

from app.main import app

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "api_fuzz_links.py"
TICKETS = ["t-a", "t-b"]
QUEUES = ["0", "q-b", "q-c"]


def _tool():
    spec = importlib.util.spec_from_file_location("api_fuzz_links", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fed(tickets=TICKETS, queues=QUEUES):
    spec = copy.deepcopy(app.openapi())
    _tool().add_links(spec, list(tickets), list(queues))
    return spec


def test_the_move_gets_every_listed_ticket_and_queue_as_examples():
    move = _fed()["paths"]["/tickets/{ticket_id}/move"]["post"]
    [param] = [p for p in move["parameters"] if p["name"] == "ticket_id"]
    assert [e["value"] for e in param["examples"].values()] == TICKETS
    body = move["requestBody"]["content"]["application/json"]["examples"]
    assert [e["value"] for e in body.values()] == [{"team_id": q} for q in QUEUES]


def test_each_list_links_to_the_move_with_the_other_half_named():
    spec = _fed()
    target = spec["paths"]["/tickets/{ticket_id}/move"]["post"]["operationId"]
    teams = spec["paths"]["/teams"]["get"]["responses"]["200"]["links"]
    assert len(teams) == len(TICKETS)
    for link, ticket in zip(teams.values(), TICKETS):
        assert link["operationId"] == target
        assert link["parameters"] == {"path.ticket_id": ticket}
        assert link["requestBody"] == {"team_id": "$response.body#/*/id"}
    for path in ("/tickets",):
        links = spec["paths"][path]["get"]["responses"]["200"]["links"]
        assert [link["requestBody"] for link in links.values()] == [{"team_id": q} for q in QUEUES]
        assert {link["parameters"]["path.ticket_id"] for link in links.values()} == {"$response.body#/*/id"}


def test_an_account_that_lists_nothing_reads_the_schema_unchanged():
    assert _fed([], []) == app.openapi()


def test_listed_keeps_open_tickets_and_working_queues_only(monkeypatch):
    tool = _tool()
    answers = {
        "/teams": [{"id": "0", "takes_tickets": True}, {"id": "idle", "takes_tickets": False},
                   {"id": "old", "takes_tickets": True, "archived": True}, {"id": "q", "takes_tickets": True}],
        "/tickets?view=all&limit=100": [{"id": f"t{i}", "status": "open"} for i in range(9)]
                                       + [{"id": "done", "status": "resolved"}, {"id": "w", "status": "waiting"}],
    }
    monkeypatch.setattr(tool, "fetch", lambda url, token: answers[url.removeprefix("http://api.test")])
    tickets, queues = tool.listed("http://api.test", "token")
    assert queues == ["0", "q"]
    assert tickets == [f"t{i}" for i in range(tool.MOST)]


def test_a_refused_list_feeds_nothing(monkeypatch):
    tool = _tool()
    monkeypatch.setattr(tool, "fetch", lambda url, token: None)
    assert tool.listed("http://api.test", "token") == ([], [])


def test_a_schema_without_the_move_fails_loudly():
    spec = copy.deepcopy(app.openapi())
    del spec["paths"]["/tickets/{ticket_id}/move"]
    with pytest.raises(SystemExit, match="POST /tickets/{ticket_id}/move"):
        _tool().add_links(spec, TICKETS, QUEUES)


def test_schemathesis_reads_the_links_as_transitions_into_the_move():
    pytest.importorskip("schemathesis")
    import schemathesis
    from schemathesis.specs.openapi.stateful import collect_transitions

    schema = schemathesis.openapi.from_dict(_fed())
    operations = [result.ok() for result in schema.get_all_operations()]
    incoming = collect_transitions(operations).operations["POST /tickets/{ticket_id}/move"].incoming
    named = {(link.source.label, link.name) for link in incoming}
    assert {("GET /teams", f"MoveListedTicket{i}") for i in range(len(TICKETS))} <= named
    for source in ("GET /tickets",):
        assert {(source, f"MoveToListedQueue{i}") for i in range(len(QUEUES))} <= named


# POST /specialties and a merge's new target take standard names only, so the pass's schema copy
# feeds both with the standard names the account's type-ahead lists.

STANDARD = ["Allergy", "Cardiology"]


def test_the_specialty_create_and_merge_get_each_standard_name_as_an_example():
    spec = copy.deepcopy(app.openapi())
    _tool().add_standard_names(spec, STANDARD)
    create = spec["paths"]["/specialties"]["post"]["requestBody"]["content"]["application/json"]["examples"]
    merge = spec["paths"]["/specialties/merge"]["post"]["requestBody"]["content"]["application/json"]["examples"]
    assert [e["value"] for e in create.values()] == [{"value": n} for n in STANDARD]
    assert [e["value"] for e in merge.values()] == [{"source_values": [], "target_value": n} for n in STANDARD]


def test_no_standard_names_leaves_the_schema_unchanged():
    spec = copy.deepcopy(app.openapi())
    _tool().add_standard_names(spec, [])
    assert spec == app.openapi()


def test_a_schema_without_the_merge_fails_loudly():
    spec = copy.deepcopy(app.openapi())
    del spec["paths"]["/specialties/merge"]
    with pytest.raises(SystemExit, match="POST /specialties/merge"):
        _tool().add_standard_names(spec, STANDARD)


def test_standard_names_keeps_canonical_specialty_entries_only(monkeypatch):
    tool = _tool()
    answer = {"matches": [{"canonical": "Allergy", "kind": "specialty", "rule": "canonical"},
                          {"canonical": "Both", "kind": "specialty", "rule": "joint"},
                          {"canonical": "Other", "kind": "procedure", "rule": "canonical"}]
                         + [{"canonical": f"S{i}", "kind": "specialty", "rule": "canonical"} for i in range(9)]}
    seen = []
    monkeypatch.setattr(tool, "fetch", lambda url, token: seen.append(url) or answer)
    assert tool.standard_names("http://api.test", "token") == ["Allergy"] + [f"S{i}" for i in range(tool.MOST - 1)]
    assert seen == ["http://api.test" + tool.SUGGEST]
    monkeypatch.setattr(tool, "fetch", lambda url, token: None)
    assert tool.standard_names("http://api.test", "token") == []


def test_the_fed_examples_reach_the_routes_code_as_the_owner(client):
    """The names the running API's type-ahead lists, sent as the fed bodies, answer 2xx for a Master (the reach the
    fuzz pass counts) and the merge of no sources uses up no catalog row."""
    from tests.conftest import auth_headers

    owner = auth_headers("owner@example.org")
    tool = _tool()
    answer = client.get(tool.SUGGEST, headers=owner)
    assert answer.status_code == 200
    names = [m["canonical"] for m in answer.json()["matches"] if m["rule"] == "canonical"][:tool.MOST]
    assert names
    before = {r["value"] for r in client.get("/specialties", headers=owner).json()}
    for name in names:
        merged = client.post("/specialties/merge", json={"source_values": [], "target_value": name}, headers=owner)
        assert merged.status_code == 200, merged.text
        assert client.post("/specialties", json={"value": name}, headers=owner).status_code in (200, 201)
    after = {r["value"] for r in client.get("/specialties", headers=owner).json()}
    assert before <= after
    off_list = client.post("/specialties/merge", json={"source_values": [], "target_value": "Zz Not A Specialty"},
                           headers=owner)
    assert off_list.status_code == 409


def test_the_addition_request_gets_one_example_per_kind_and_each_answers_201_for_a_master(client):
    from tests.conftest import auth_headers

    tool = _tool()
    spec = copy.deepcopy(app.openapi())
    tool.add_addition_examples(spec)
    media = spec["paths"]["/requests/addition"]["post"]["requestBody"]["content"]["application/json"]
    bodies = [e["value"] for e in media["examples"].values()]
    assert sorted(b["kind"] for b in bodies) == ["insurer", "specialty", "town"]
    for body in bodies:
        answer = client.post("/requests/addition", json=body, headers=auth_headers("owner@example.org"))
        assert answer.status_code == 201, answer.text


def test_the_plan_add_gets_each_listed_line_and_each_answers_201_for_a_master(client, db_session):
    from app.models import InsuranceNode
    from tests.conftest import auth_headers

    tool = _tool()
    db_session.add(InsuranceNode(id="ins-x", level="insurer", name="Synthetic Insurer", insurer="Synthetic Insurer",
                                 kind="carrier", states=["WI"]))
    db_session.flush()
    db_session.add(InsuranceNode(id="ins-x-medicaid", parent_id="ins-x", level="line", name="Synthetic Insurer Medicaid",
                                 insurer="Synthetic Insurer", line="Medicaid", kind="carrier", states=["WI"]))
    db_session.commit()
    owner = auth_headers("owner@example.org")
    listed = client.get(tool.INSURERS, headers=owner)
    assert listed.status_code == 200
    ref_ids = [r["ref_id"] for r in listed.json()][:tool.MOST]
    assert ref_ids == ["ins-x-medicaid"]
    spec = copy.deepcopy(app.openapi())
    tool.add_plan_examples(spec, ref_ids)
    media = spec["paths"]["/catalog/insurance-plans"]["post"]["requestBody"]["content"]["application/json"]
    for example in media["examples"].values():
        assert client.post("/catalog/insurance-plans", json=example["value"], headers=owner).status_code == 201
    unchanged = copy.deepcopy(app.openapi())
    tool.add_plan_examples(unchanged, [])
    assert unchanged == app.openapi()


def test_listed_lines_reads_ref_ids_and_feeds_nothing_when_refused(monkeypatch):
    tool = _tool()
    monkeypatch.setattr(tool, "fetch", lambda url, token: [{"ref_id": f"l{i}"} for i in range(9)] + [{"x": 1}])
    assert tool.listed_lines("http://api.test", "t") == [f"l{i}" for i in range(tool.MOST)]
    monkeypatch.setattr(tool, "fetch", lambda url, token: {"detail": "no"})
    assert tool.listed_lines("http://api.test", "t") == []


def test_the_rename_gets_each_held_specialty_onto_a_standard_name_paired_in_order():
    spec = copy.deepcopy(app.openapi())
    _tool().add_rename_examples(spec, ["Held A", "Held B", "Held C"], STANDARD[:2])
    examples = spec["paths"]["/specialties/rename"]["patch"]["requestBody"]["content"]["application/json"]["examples"]
    assert [e["value"] for e in examples.values()] == [{"old_value": "Held A", "new_value": STANDARD[0]},
                                                       {"old_value": "Held B", "new_value": STANDARD[1]}]


def test_no_held_specialty_leaves_the_rename_unchanged_and_a_missing_rename_fails_loudly():
    spec = copy.deepcopy(app.openapi())
    _tool().add_rename_examples(spec, [], STANDARD)
    assert spec == app.openapi()
    del spec["paths"]["/specialties/rename"]
    with pytest.raises(SystemExit, match="PATCH /specialties/rename"):
        _tool().add_rename_examples(spec, ["Held A"], STANDARD)


def test_held_specialties_reads_values_and_feeds_nothing_when_refused(monkeypatch):
    tool = _tool()
    monkeypatch.setattr(tool, "fetch", lambda url, token: [{"value": f"V{i}", "count": 1} for i in range(9)] + [{}])
    assert tool.held_specialties("http://api.test", "token") == [f"V{i}" for i in range(tool.MOST)]
    monkeypatch.setattr(tool, "fetch", lambda url, token: None)
    assert tool.held_specialties("http://api.test", "token") == []


def test_the_fed_rename_reaches_the_routes_code_as_the_owner(client):
    """A held specialty renamed onto a name the type-ahead lists answers 2xx for a Master; an off-list name 409."""
    from tests.conftest import auth_headers

    owner = auth_headers("owner@example.org")
    tool = _tool()
    answer = client.get(tool.SUGGEST, headers=owner)
    names = [m["canonical"] for m in answer.json()["matches"] if m["rule"] == "canonical"][:tool.MOST]
    held = [r["value"] for r in client.get("/specialties", headers=owner).json()][:tool.MOST]
    assert names and held
    off_list = client.patch("/specialties/rename", json={"old_value": held[0], "new_value": "Zz Not A Specialty"},
                            headers=owner)
    assert off_list.status_code == 409
    renamed = client.patch("/specialties/rename", json={"old_value": held[0], "new_value": names[0]}, headers=owner)
    assert renamed.status_code == 200, renamed.text


# PUT /teams/{team_id}/members/{user_id}: the seed's team "0" is Master triage, which takes no members (409), so the
# copy feeds the member place with the account's listed working teams and active people.

MEMBER_PATH = "/teams/{team_id}/members/{user_id}"
TEAMS_LISTED = ["team-a", "team-b"]
PEOPLE_LISTED = ["u-a", "u-b", "u-c"]


def test_listed_members_keeps_working_teams_and_active_people_only(monkeypatch):
    tool = _tool()
    answers = {
        "/teams": [{"id": "0", "kind": "master_triage"}, {"id": "all", "kind": "all_staff"},
                   {"id": "old", "kind": "team", "archived": True}]
                  + [{"id": f"t{i}", "kind": "team", "archived": False} for i in range(9)],
        "/users": [{"id": "gone", "disabled_at": "2026-11-01T00:00:00Z"}, {"disabled_at": None}]
                  + [{"id": f"u{i}", "disabled_at": None} for i in range(9)],
    }
    monkeypatch.setattr(tool, "fetch", lambda url, token: answers[url.removeprefix("http://api.test")])
    teams, people = tool.listed_members("http://api.test", "token")
    assert teams == [f"t{i}" for i in range(tool.MOST)]
    assert people == [f"u{i}" for i in range(tool.MOST)]
    monkeypatch.setattr(tool, "fetch", lambda url, token: None)
    assert tool.listed_members("http://api.test", "token") == ([], [])


def test_the_member_place_gets_listed_teams_and_people_as_examples_and_links_from_the_users_list():
    spec = copy.deepcopy(app.openapi())
    _tool().add_member_examples(spec, TEAMS_LISTED, PEOPLE_LISTED)
    member = spec["paths"][MEMBER_PATH]["put"]
    params = {p["name"]: p for p in member["parameters"] if p["in"] == "path"}
    assert [e["value"] for e in params["team_id"]["examples"].values()] == TEAMS_LISTED
    assert [e["value"] for e in params["user_id"]["examples"].values()] == PEOPLE_LISTED
    body = member["requestBody"]["content"]["application/json"]["examples"]
    assert [e["value"] for e in body.values()] == [{"is_lead": False}]
    links = spec["paths"]["/users"]["get"]["responses"]["200"]["links"]
    assert len(links) == len(TEAMS_LISTED)
    for link, team in zip(links.values(), TEAMS_LISTED):
        assert link["operationId"] == member["operationId"]
        assert link["parameters"] == {"path.team_id": team, "path.user_id": "$response.body#/*/id"}
        assert link["x-schemathesis"] == {"is_inferred": True, "merge_body": True}


def test_an_empty_team_or_people_list_leaves_the_schema_unchanged():
    for teams, people in (([], PEOPLE_LISTED), (TEAMS_LISTED, []), ([], [])):
        spec = copy.deepcopy(app.openapi())
        _tool().add_member_examples(spec, teams, people)
        assert spec == app.openapi()


def test_a_schema_without_the_member_place_or_the_users_list_fails_loudly():
    for path, method in ((MEMBER_PATH, "PUT"), ("/users", "GET")):
        spec = copy.deepcopy(app.openapi())
        del spec["paths"][path][method.lower()]
        with pytest.raises(SystemExit, match=f"{method} {path}"):
            _tool().add_member_examples(spec, TEAMS_LISTED, PEOPLE_LISTED)


def test_schemathesis_reads_the_users_links_as_transitions_into_the_member_place():
    pytest.importorskip("schemathesis")
    import schemathesis
    from schemathesis.specs.openapi.stateful import collect_transitions

    spec = copy.deepcopy(app.openapi())
    _tool().add_member_examples(spec, TEAMS_LISTED, PEOPLE_LISTED)
    schema = schemathesis.openapi.from_dict(spec)
    operations = [result.ok() for result in schema.get_all_operations()]
    incoming = collect_transitions(operations).operations[f"PUT {MEMBER_PATH}"].incoming
    named = {(link.source.label, link.name) for link in incoming}
    assert {("GET /users", f"PlaceOnListedTeam{i}") for i in range(len(TEAMS_LISTED))} <= named


def test_each_fed_pair_answers_2xx_for_the_owner(client, monkeypatch):
    """The working teams and people the running API lists, placed as the owner, answer 2xx (the reach the fuzz pass
    counts); the triage team the seed puts first is not fed."""
    from tests.conftest import auth_headers

    owner = auth_headers("owner@example.org")
    for name in ("Reach Fed A", "Reach Fed B"):
        assert client.post("/teams", json={"name": name, "ceiling": "staff"}, headers=owner).status_code == 201
    tool = _tool()

    def fetch(url, token):
        answer = client.get(url.removeprefix("http://api.test"), headers=owner)
        return answer.json() if answer.status_code == 200 else None

    monkeypatch.setattr(tool, "fetch", fetch)
    teams, people = tool.listed_members("http://api.test", "token")
    assert teams and people
    kinds = {t["id"]: t["kind"] for t in client.get("/teams", headers=owner).json()}
    assert {kinds[t] for t in teams} == {"team"}
    for team_id in teams:
        for user_id in people:
            placed = client.put(f"/teams/{team_id}/members/{user_id}", json={"is_lead": False}, headers=owner)
            assert placed.status_code == 200, (team_id, user_id, placed.text)
