"""Two alerts an OWASP ZAP scan can raise against the API, modeled on the rules' own decision paths.

Both tests model the rule's decision path (ZAP 2.17, ascanrules release 78) and replay its exact requests.

1. Rule 40018 (SQL Injection) on `GET /tickets`, params `q` and
   `team_id`, attack `%`. ZAP's OpenAPI import sends every optional filter
   empty (`team_id=&status=&category=&q=`). If an empty value fails each
   filter's pattern, the "original" request is a 422 listing four failing
   fields. `SqlInjectionScanRule.testBooleanBasedSqlInjection` (its check 2)
   compares response BODIES only (`compareResponses`: the body with the sent
   values stripped, plus the Location header on a redirect; never the status):
   - "true" = original + `%`: still fails the same four patterns, and the 422
     body never echoes the input, so it equals the original body;
   - "false" = original + `XYZABCDEFGHIJ`: for `team_id` that PASSES
     `^[A-Za-z0-9-]{1,64}$` (one failing field fewer); for `q` it trips
     `max_length=8` (`string_too_long`, a different message). Body differs.
   original == true != false is the alert ("data was returned for the
   original parameter ... restricting the data").
   So an empty filter means no filter (as if absent), and the original is
   a 200 list; and `team_id` is a team id (a UUID, the only form `teams.id`
   takes), so no SQL-shaped value is a valid filter. Every one of ZAP's
   payloads is then a 422 while the original is a 200: no check can find
   "true == original". Validation is stricter, never looser.

2. Rule 10104 (User Agent Fuzzer) on `POST /catalog/custom-columns`.
   `UserAgentScanRule.isResponseDifferentFromOriginal` compares each replay
   (12 user agents) with the BASE message (the import's own request, never
   re-sent): status code different, or `HttpResponseBody.hashCode()`
   different. Headers are not compared. If the base is the first create (201,
   the new row) and every replay finds the row (200, the same row), the
   status differs on every replay and the rule raises an alert for each.
   So a duplicate create answers exactly what the first create
   answered -- 201 and the stored row -- for the three catalog creates and
   the specialty/subspecialty creates. "New" versus "already in your list"
   moves to a response header, `X-Add-Result: created | existing`, which the
   rule never reads (the app reads only the status, and shows "added" for a
   duplicate, never an error).

3. Rule 10104 on `POST /teams`: the base create answers 201 and
   twelve replays that answered 409 "A team with that name already exists"
   would raise the same alert. So a repeat of an active team's name (case aside)
   answers 201 with the stored team and `X-Add-Result: existing`; nothing is
   stored or audited. The duplicate check runs before the 50-team cap,
   since a repeat stores nothing. The app turns `existing` back into the
   duplicate message, so what a Master sees is unchanged. Renames keep their
   409 (not replayed by 10104).
"""
import html
from urllib.parse import quote, urlencode

import pytest

from app.main import ALLOWED_ORIGINS
from app.models import CustomColumn, InsurancePlan, LocationMapping, Specialty, Subspecialty, Team, UsageEvent

from ._teams_helpers import clinic, headers
from .conftest import auth_headers

# --- SqlInjectionScanRule (ascanrules release 78) constants ------

SQL_LOGIC_AND_TRUE = (" AND 1=1 -- ", "' AND '1'='1' -- ", '" AND "1"="1" -- ', " AND 1=1", "' AND '1'='1",
                      '" AND "1"="1', "%", "%'  -- ", '%"  -- ')
SQL_LOGIC_AND_FALSE = (" AND 1=2 -- ", "' AND '1'='2' -- ", '" AND "1"="2" -- ', " AND 1=2", "' AND '1'='2",
                       '" AND "1"="2', "XYZABCDEFGHIJ", "XYZABCDEFGHIJ'  -- ", 'XYZABCDEFGHIJ"  -- ')
SQL_LOGIC_OR_TRUE = (" OR 1=1 -- ", "' OR '1'='1' -- ", '" OR "1"="1" -- ', " OR 1=1", "' OR '1'='1",
                     '" OR "1"="1', "%", "%'  -- ", '%"  -- ')
SQL_UNION_APPENDAGES = (" UNION ALL select NULL -- ", "' UNION ALL select NULL -- ",
                        '" UNION ALL select NULL -- ', ") UNION ALL select NULL -- ",
                        "') UNION ALL select NULL -- ", '") UNION ALL select NULL -- ')
SQL_CHECK_ERR = ("'", '"', ";", "'(", ")", "(", "NULL", "'\"")
ORDER_BY = (" ASC  -- ", " DESC  -- ")

# The exact query ZAP's OpenAPI import sends.
IMPORTED = [("view", "for_me"), ("team_id", ""), ("status", ""), ("category", ""), ("q", ""),
            ("page", "1"), ("limit", "50")]


def _strip(body: str, value: str) -> str:
    """`stripOff`: the value as sent, URL-encoded, HTML-encoded, both, and
    XML-escaped, each removed as a literal."""
    if not value:
        return body
    for form in (value, quote(value, safe=""), html.escape(value), html.escape(quote(value, safe="")),
                 html.escape(value, quote=True)):
        body = body.replace(form, "")
    return body


def _same(base, base_value, resp, value) -> bool:
    """`compareResponses` == 1: Location only matters on a redirect pair; else
    the bodies, each stripped of both values sent."""
    if base.status_code == resp.status_code and 300 <= base.status_code < 400 \
            and base.headers.get("location") != resp.headers.get("location"):
        return False
    a = _strip(_strip(base.text, value), base_value)
    b = _strip(_strip(resp.text, value), base_value)
    return a == b


def _sqli_alerts(get, params, name):
    """Replays SqlInjectionScanRule's checks for one parameter and returns
    the alert conditions met (empty = no alert). Also returns every attack
    response so the caller can assert on them."""
    original = dict(params)[name]

    def send(value):
        return get([(k, value if k == name else v) for k, v in params])

    base = send(original)
    alerts, sent = [], []

    def attack(value):
        resp = send(value)
        sent.append((value, resp))
        return resp

    # Check 1, error based: a database error text in the answer.
    for suffix in SQL_CHECK_ERR:
        resp = attack(original + suffix)
        low = resp.text.lower()
        if any(word in low for word in ("syntax error", "psycopg", "sqlalchemy", "sqlite", "postgres",
                                        "unterminated", "select ")):
            alerts.append(("error", suffix))
    # Check 4, expression based (an integer original only).
    if original.lstrip("-").isdigit():
        n = int(original)
        for first, confirm in ((f"{n + 2}-2", f"{n + 3}-2"), (f"{n * 2}/2", f"{n * 3}/2")):
            if _same(base, original, attack(first), first) and not _same(base, original, attack(confirm),
                                                                           confirm):
                alerts.append(("expression", first))
    # Check 2, boolean based.
    for i, true_suffix in enumerate(SQL_LOGIC_AND_TRUE):
        t = original + true_suffix
        if not _same(base, original, attack(t), t):
            continue
        f = original + SQL_LOGIC_AND_FALSE[i]
        if not _same(base, original, attack(f), f):
            alerts.append(("boolean AND", t))
            continue
        o = original + SQL_LOGIC_OR_TRUE[i]
        if not _same(base, original, attack(o), o):
            alerts.append(("boolean OR", o))
    # Check 2a, boolean based where the original returned no data.
    for i, or_suffix in enumerate(SQL_LOGIC_OR_TRUE):
        o = original + or_suffix
        if not len(attack(o).text) > len(base.text) * 1.2:
            continue
        f = original + SQL_LOGIC_AND_FALSE[i]
        resp = attack(f)
        if resp.text == base.text or _same(base, original, resp, f):
            alerts.append(("no data", o))
    # Check 3, union based: error text, as check 1.
    for suffix in SQL_UNION_APPENDAGES:
        if "union" in attack(original + suffix).text.lower():
            alerts.append(("union", suffix))
    # Check X, ORDER BY.
    asc, desc = original + ORDER_BY[0], original + ORDER_BY[1]
    if _same(base, original, attack(asc), asc) and not _same(base, original, attack(desc), desc):
        alerts.append(("order by", asc))
    return base, alerts, sent


@pytest.fixture()
def c(db_session):
    return clinic(db_session)


def _file(client, who, **body):
    payload = {"category": "data_problem", "subject": "Wrong fax: Brindlecove Cardiology", "body": "The fax bounces."}
    payload.update(body)
    resp = client.post("/tickets", json=payload, headers=headers(who))
    assert resp.status_code == 201, resp.text
    return resp.json()


def _getter(client, who):
    return lambda params: client.get("/tickets?" + urlencode(params), headers=headers(who))


# --- 1. Rule 40018 on GET /tickets --------------------------------------------

def test_the_imported_request_is_a_list_and_blank_filters_are_no_filters(client, c):
    _file(client, c["rosa"])
    _file(client, c["dev"], category="question")
    get = _getter(client, c["priya"])
    imported = get(IMPORTED)
    assert imported.status_code == 200, imported.text
    plain = get([("view", "for_me"), ("page", "1"), ("limit", "50")])
    assert imported.json() == plain.json() and imported.json()
    assert imported.headers["X-Total-Count"] == plain.headers["X-Total-Count"]


@pytest.mark.parametrize("who,with_tickets", [("priya", True), ("maureen", True), ("luis", False)],
                         ids=["lead-with-data", "master-with-data", "empty-for-me"])
@pytest.mark.parametrize("name", ["team_id", "q", "status", "category", "view", "page", "limit"])
def test_zaps_sql_injection_checks_never_match_on_the_ticket_list(client, c, who, with_tickets, name):
    """The rule's whole sequence for each parameter of the imported request,
    for a caller with tickets for them and one with none (check 2a's case):
    no condition is met, and every payload is refused before any query."""
    if with_tickets:
        _file(client, c["rosa"])
        _file(client, c["dev"], category="bug")
    base, alerts, sent = _sqli_alerts(_getter(client, c[who]), IMPORTED, name)
    assert base.status_code == 200, base.text
    assert alerts == [], alerts
    assert sent
    for value, resp in sent:
        assert resp.status_code == 422, (name, value, resp.status_code, resp.text)


@pytest.mark.parametrize("name,original", [("team_id", None), ("q", "1"), ("status", "open")])
def test_zaps_checks_never_match_from_a_real_filter_value(client, c, name, original):
    """The same sequence when the original is a real value (a team queue, a
    ticket number, a status): the payload built on it is never valid."""
    first = _file(client, c["rosa"])
    params = [("view", "team"), ("team_id", c["referrals"].id), ("status", ""), ("q", "")]
    if name == "q":
        params[3] = ("q", str(first["number"]))
    if name == "status":
        params[2] = ("status", original)
    base, alerts, sent = _sqli_alerts(_getter(client, c["priya"]), params, name)
    assert base.status_code == 200 and base.json(), base.text
    assert alerts == [], alerts
    assert all(resp.status_code == 422 for _value, resp in sent), [(v, r.status_code) for v, r in sent]


@pytest.mark.parametrize("value", ["XYZABCDEFGHIJ", "%", "abc-123", "Referrals", "1' OR '1'='1",
                                   "00000000-0000-0000-0000-00000000000g"])
def test_team_id_must_be_a_team_id(client, c, value):
    resp = client.get("/tickets?" + urlencode({"view": "team", "team_id": value}), headers=headers(c["priya"]))
    assert resp.status_code == 422, resp.text


def test_team_filter_is_still_scoped_to_the_callers_clinic(client, db_session, c):
    """Tenant isolation unchanged: a real team id of another clinic is a 404,
    the caller's own team lists its queue, a well-formed unknown id is a 404."""
    other = clinic(db_session)
    _file(client, c["rosa"])
    mine = client.get("/tickets", params={"view": "team", "team_id": c["referrals"].id}, headers=headers(c["priya"]))
    assert mine.status_code == 200 and mine.json()
    theirs = client.get("/tickets", params={"view": "team", "team_id": other["referrals"].id},
                        headers=headers(c["maureen"]))
    assert theirs.status_code == 404
    unknown = client.get("/tickets", params={"view": "team", "team_id": "0b0c3f4e-1111-4222-8333-444455556666"},
                         headers=headers(c["maureen"]))
    assert unknown.status_code == 404


def test_a_blank_team_id_on_the_team_view_is_still_no_team(client, c):
    resp = client.get("/tickets?view=team&team_id=", headers=headers(c["priya"]))
    assert resp.status_code == 404, resp.text


# --- 2. Rule 10104 on the catalog and specialty creates ------------------------

STEWARD = auth_headers("steward@example.org")

# UserAgentScanRule.USER_AGENTS (ascanrules release 78), in its order.
USER_AGENTS = (
    "Mozilla/4.0 (compatible; MSIE 8.0; Windows NT 6.1)",
    "Mozilla/4.0 (compatible; MSIE 7.0; Windows NT 6.0)",
    "Mozilla/4.0 (compatible; MSIE 6.0; Windows NT 5.1)",
    "Mozilla/5.0 (Windows NT 10.0; Trident/7.0; rv:11.0) like Gecko",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/75.0.3739.0 "
    "Safari/537.36 Edg/75.0.109.0",
    "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
    "msnbot/1.1 (+http://search.msn.com/msnbot.htm)",
    "Mozilla/5.0 (compatible; Yahoo! Slurp; http://help.yahoo.com/help/us/ysearch/slurp)",
    "Mozilla/5.0 (iPhone; U; CPU iPhone OS 3_0 like Mac OS X; en-us) AppleWebKit/528.18 (KHTML, like Gecko) "
    "Version/4.0 Mobile/7A341 Safari/528.16",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 8_0_2 like Mac OS X) AppleWebKit/600.1.4 (KHTML, like Gecko) "
    "Version/8.0 Mobile/12A366 Safari/600.1.4",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:93.0) Gecko/20100101 Firefox/91.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 "
    "Safari/537.36",
)

# (route, the import's body, model) -- the import's own values ("ZAP", "John Doe").
CREATES = [
    # POST /catalog/insurance-plans does not store a typed name (a name off the
    # list answers 409, the same body every time); its ZAP sequences are pinned in
    # tests/test_insurance_options.py (test_zap_*).
    ("/catalog/custom-columns", {"name": "ZAP"}, CustomColumn),
    # POST /catalog/locations is gone (the town list is GET /catalog/places).
    # A new specialty or subspecialty is a standard name; a name off the list
    # answers the same fixed 409 every time (tests/test_specialty_write_guard.py), so a replay matches it too.
    ("/specialties", {"value": "Sleep Medicine"}, Specialty),
    ("/subspecialties", {"value": "Breast Surgery"}, Subspecialty),
]
CREATE_IDS = ["custom-columns", "specialties", "subspecialties"]


@pytest.mark.parametrize("route,body,model", CREATES, ids=CREATE_IDS)
def test_every_user_agent_replay_answers_what_the_first_create_answered(client, seeded, db_session, route, body,
                                                                         model):
    """isResponseDifferentFromOriginal: same status code and the same body
    bytes (hashCode) as the base -- the import's first create."""
    base = client.post(route, json=body, headers=STEWARD)
    assert base.status_code == 201, base.text
    before = db_session.query(model).count()
    for agent in USER_AGENTS:
        replay = client.post(route, json=body, headers={**STEWARD, "User-Agent": agent})
        assert replay.status_code == base.status_code, (agent, replay.status_code, replay.text)
        assert replay.content == base.content, (agent, replay.text, base.text)
    db_session.expire_all()
    assert db_session.query(model).count() == before, "a replay stored a second row"


@pytest.mark.parametrize("route,body,model", CREATES, ids=CREATE_IDS)
def test_the_add_result_header_tells_new_from_already_there(client, seeded, route, body, model):
    """The add result travels out of band: `created` on the first add, `existing`
    on every add of a name already there."""
    first = client.post(route, json=body, headers=STEWARD)
    again = client.post(route, json=body, headers=STEWARD)
    assert (first.status_code, again.status_code) == (201, 201)
    assert first.headers["X-Add-Result"] == "created"
    assert again.headers["X-Add-Result"] == "existing"
    assert again.json() == first.json()


def test_the_add_result_header_is_readable_cross_origin(client, seeded):
    origin = sorted(ALLOWED_ORIGINS)[0]
    resp = client.post("/catalog/custom-columns", json={"name": "Cross Origin"},
                       headers={**STEWARD, "Origin": origin})
    assert resp.status_code == 201
    exposed = [h.strip().lower() for h in resp.headers["access-control-expose-headers"].split(",")]
    assert "x-add-result" in exposed


# --- 3. Rule 10104 on POST /teams ----------------------------------

# The import's own body for POST /teams.
TEAM_IMPORT = {"name": "ZAP", "description": "Zaproxy alias impedit expedita quisquam pariatur exercitationem. "
               "Nemo rerum eveniet dolores rem quia dignissimos.", "ceiling": "lite"}


def _teams(db, org_id):
    db.expire_all()
    return db.query(Team).filter(Team.org_id == org_id).count()


def _created_audits(db):
    return db.query(UsageEvent).filter(UsageEvent.event_type == "team.created").count()


def test_every_user_agent_replay_of_a_team_create_answers_what_the_first_answered(client, db_session, c):
    base = client.post("/teams", json=TEAM_IMPORT, headers=headers(c["maureen"]))
    assert base.status_code == 201, base.text
    assert base.headers["X-Add-Result"] == "created"
    before, audits = _teams(db_session, c["org"].id), _created_audits(db_session)
    for agent in USER_AGENTS:
        replay = client.post("/teams", json=TEAM_IMPORT, headers={**headers(c["maureen"]), "User-Agent": agent})
        assert replay.status_code == base.status_code, (agent, replay.status_code, replay.text)
        assert replay.content == base.content, (agent, replay.text, base.text)
        assert replay.headers["X-Add-Result"] == "existing"
    assert _teams(db_session, c["org"].id) == before, "a replay stored a second team"
    assert _created_audits(db_session) == audits, "a replay was audited as a create"


def test_a_repeat_name_answers_the_stored_team_as_the_list_shows_it(client, db_session, c):
    """Case aside, an active team's name answers that team, unchanged (its
    own ceiling, description and routes), whatever the repeat asked for."""
    listed = {t["id"]: t for t in client.get("/teams", headers=headers(c["maureen"])).json()}
    resp = client.post("/teams", json={"name": "referrals", "description": "Other words", "ceiling": "lite"},
                       headers=headers(c["maureen"]))
    assert resp.status_code == 201 and resp.headers["X-Add-Result"] == "existing"
    assert resp.json() == listed[c["referrals"].id]
    assert resp.json()["receives"] == ["data_problem", "question"]
    db_session.expire_all()
    assert db_session.get(Team, c["referrals"].id).ceiling == "steward"


def test_a_repeat_name_at_the_team_cap_is_still_the_stored_team(client, db_session, c, monkeypatch):
    from app.routers import teams as teams_router
    base = client.post("/teams", json=TEAM_IMPORT, headers=headers(c["maureen"]))
    assert base.status_code == 201
    monkeypatch.setattr(teams_router, "MAX_ACTIVE_TEAMS", teams_router._active_team_count(db_session, c["org"].id))
    replay = client.post("/teams", json=TEAM_IMPORT, headers={**headers(c["maureen"]), "User-Agent": USER_AGENTS[0]})
    assert (replay.status_code, replay.content) == (201, base.content)
    assert replay.headers["X-Add-Result"] == "existing"
    new = client.post("/teams", json={"name": "One too many", "ceiling": "staff"}, headers=headers(c["maureen"]))
    assert new.status_code == 409 and "at most" in new.json()["detail"]


def test_an_archived_teams_name_can_be_used_again(client, db_session, c):
    first = client.post("/teams", json={"name": "Billing", "ceiling": "staff"}, headers=headers(c["maureen"]))
    assert first.status_code == 201
    archived = client.post(f"/teams/{first.json()['id']}/archive", json={}, headers=headers(c["maureen"]))
    assert archived.status_code == 200, archived.text
    again = client.post("/teams", json={"name": "Billing", "ceiling": "staff"}, headers=headers(c["maureen"]))
    assert again.status_code == 201 and again.headers["X-Add-Result"] == "created"
    assert again.json()["id"] != first.json()["id"]


def test_a_rename_onto_a_taken_name_is_still_refused(client, c):
    resp = client.patch(f"/teams/{c['prior_auth'].id}", json={"name": "REFERRALS"}, headers=headers(c["maureen"]))
    assert resp.status_code == 409


def test_the_team_create_documents_its_add_result_header():
    from app.main import app
    created = app.openapi()["paths"]["/teams"]["post"]["responses"]["201"]
    assert "X-Add-Result" in created.get("headers", {})
