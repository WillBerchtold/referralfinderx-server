"""One request for several new names.

`POST /requests/addition` also takes `names: [{name, list}]` (1-10; `name` 1-80 after trim; `list` specialty or
subspecialty) with `kind: "specialty"` and no `text`. One ticket whose first message is one line per name
(`Specialty: <name>` / `Subspecialty: <name>`), one `vendor_requests` row, one alert. A name the standard list already
knows refuses the whole request (`on_standard_list`, standard data only). Staff may send `names`; `text` stays
Advanced and up; Lite never.

Every name and value here is synthetic; no health center is named."""
from __future__ import annotations


import pytest


from app import alerts, vocabulary
from app.models import SupportTicket, TicketMessage, VendorRequest

from ._teams_helpers import clinic, headers

ROUTE = "/requests/addition"
FIVE = [
    {"name": "Qqalpha Medicine", "list": "specialty"},
    {"name": "Qqbeta Care", "list": "subspecialty"},
    {"name": "Qqgamma Clinic", "list": "specialty"},
    {"name": "Qqdelta Service", "list": "subspecialty"},
    {"name": "Qqepsilon Therapy", "list": "specialty"},
]
FIVE_LINES = ["Specialty: Qqalpha Medicine", "Tag: Qqbeta Care", "Specialty: Qqgamma Clinic",
              "Tag: Qqdelta Service", "Specialty: Qqepsilon Therapy"]


@pytest.fixture(autouse=True)
def _real_savepoints(sqlite_real_savepoints):
    """The ticket insert runs inside a savepoint: SQLite must begin before it."""


@pytest.fixture()
def c(db_session):
    return clinic(db_session)


@pytest.fixture(params=["held", "granted"])
def any_clinic(request, db_session):
    """A clinic without specialty links (the default) and one with them: the request is the same for both."""
    out = clinic(db_session)
    if request.param == "granted":
        out["org"].specialty_links = True
        db_session.commit()
    return out


def _post(client, who, body):
    return client.post(ROUTE, json=body, headers=headers(who))


def _names(*items):
    return {"kind": "specialty", "names": [{"name": n, "list": li} for n, li in items]}


def _nothing_written(db):
    db.expire_all()
    assert db.query(VendorRequest).count() == 0
    assert db.query(SupportTicket).count() == 0
    assert db.query(TicketMessage).count() == 0


# --- five names, one ticket, one message, one row, one alert; every reader still works ------------------------


def test_five_names_make_one_ticket_one_message_one_row_one_alert(client, db_session, any_clinic, caplog):
    c = any_clinic
    with caplog.at_level("WARNING", logger="app.alerts"):
        resp = _post(client, c["priya"], {"kind": "specialty", "names": FIVE})
    assert resp.status_code == 201, resp.text
    out = resp.json()
    assert set(out) == {"ticket_id", "ref", "kind", "names"}
    assert out["kind"] == "specialty" and out["names"] == 5 and out["ref"].startswith("T-")
    db_session.expire_all()
    req = db_session.query(VendorRequest).one()
    assert req.addition_kind == "specialty" and req.org_id == c["org"].id and req.status == "sent"
    ticket = db_session.query(SupportTicket).one()
    assert ticket.id == out["ticket_id"] == req.ticket_id
    assert ticket.category == "addition" and ticket.subject == "Add a specialty to the standard list"
    msg = db_session.query(TicketMessage).one()
    assert msg.body.split("\n") == FIVE_LINES
    lines = [r.getMessage() for r in caplog.records if r.name == "app.alerts" and "ticket_received" in r.getMessage()]
    assert len(lines) == 1 and "Qq" not in lines[0]


def test_the_clinic_ticket_view_reads_the_multi_line_body(client, db_session, c):
    resp = _post(client, c["dev"], {"kind": "specialty", "names": FIVE})
    assert resp.status_code == 201, resp.text
    tid = resp.json()["ticket_id"]
    for who in ("dev", "maureen"):
        one = client.get(f"/tickets/{tid}", headers=headers(c[who]))
        assert one.status_code == 200, one.text
        assert "\\n".join(FIVE_LINES) in one.text or all(line in one.text for line in FIVE_LINES)
    listed = client.get("/tickets?view=raised", headers=headers(c["dev"]))
    assert listed.status_code == 200, listed.text
    assert [t["id"] for t in listed.json()] == [tid]
    triage = client.get("/tickets?view=triage", headers=headers(c["maureen"]))
    assert triage.status_code == 200, triage.text
    assert tid in [t["id"] for t in triage.json()]


def test_one_name_is_one_line(client, db_session, c):
    resp = _post(client, c["priya"], _names(("Qqsolo Medicine", "subspecialty")))
    assert resp.status_code == 201, resp.text
    assert resp.json()["names"] == 1
    db_session.expire_all()
    assert db_session.query(TicketMessage).one().body == "Tag: Qqsolo Medicine"


def test_names_are_trimmed_and_tech_details_kept(client, db_session, c):
    body = {"kind": "specialty", "names": [{"name": "  Qqtrim  Care ", "list": "specialty"}],
            "tech_details": {"browser": "Chrome 156"}}
    resp = _post(client, c["priya"], body)
    assert resp.status_code == 201, resp.text
    db_session.expire_all()
    assert db_session.query(TicketMessage).one().body == "Specialty: Qqtrim  Care"
    assert db_session.query(SupportTicket).one().tech_details == {"browser": "Chrome 156"}


# --- validation, nothing written --------------------------------------------------------------------------------


@pytest.mark.parametrize("body", [
    {"kind": "specialty", "names": []},
    {"kind": "specialty", "names": [{"name": f"Qqname {i}", "list": "specialty"} for i in range(11)]},
    {"kind": "specialty", "names": [{"name": "", "list": "specialty"}]},
    {"kind": "specialty", "names": [{"name": "   ", "list": "specialty"}]},
    {"kind": "specialty", "names": [{"name": "Q" * 81, "list": "specialty"}]},
    {"kind": "specialty", "names": [{"name": "Qqok", "list": "insurer"}]},
    {"kind": "specialty", "names": [{"name": "Qqok", "list": "Specialty"}]},
    {"kind": "specialty", "names": [{"name": "Qqok"}]},
    {"kind": "specialty", "names": [{"name": "Qqok", "list": "specialty", "extra": 1}]},
    {"kind": "specialty", "names": [{"name": 5, "list": "specialty"}]},
    {"kind": "specialty", "names": ["Qqok"]},
    {"kind": "specialty", "names": "Qqok"},
    {"kind": "specialty", "names": None},
    {"kind": "specialty", "text": "Qqtext", "names": [{"name": "Qqok", "list": "specialty"}]},
    {"kind": "specialty"},
    {"kind": "insurer", "names": [{"name": "Qqok", "list": "specialty"}]},
    {"kind": "town", "names": [{"name": "Qqok", "list": "specialty"}]},
    {"names": [{"name": "Qqok", "list": "specialty"}]},
    {"kind": "specialty", "lines": ["Commercial"], "names": [{"name": "Qqok", "list": "specialty"}]},
])
def test_bad_bodies_are_400_and_nothing_is_written(client, db_session, c, body):
    resp = _post(client, c["priya"], body)
    assert resp.status_code == 400, resp.text
    _nothing_written(db_session)


@pytest.mark.parametrize("name", ["Q", "Q" * 80])
def test_name_bounds_accept_1_and_80(client, db_session, c, name):
    assert _post(client, c["priya"], _names((name, "specialty"))).status_code == 201


def test_ten_names_are_accepted(client, db_session, c):
    resp = _post(client, c["priya"], _names(*[(f"Qqten {i}", "specialty") for i in range(10)]))
    assert resp.status_code == 201, resp.text
    assert resp.json()["names"] == 10


def test_duplicates_are_dropped_not_refused(client, db_session, c):
    body = _names(("Qqdup Care", "specialty"), ("qqdup   care", "subspecialty"), ("Qqother", "specialty"),
                  (" QQDUP CARE ", "specialty"))
    resp = _post(client, c["priya"], body)
    assert resp.status_code == 201, resp.text
    assert resp.json()["names"] == 2
    db_session.expire_all()
    assert db_session.query(TicketMessage).one().body.split("\n") == ["Specialty: Qqdup Care",
                                                                       "Specialty: Qqother"]


# --- a patient-shaped or markup name refuses the whole request, naming its position only ------------------------


@pytest.mark.parametrize("bad", ["SYNTHETIC SSN 000-00-0000", "<b>Qqbold</b>", "Qqline\nSpecialty: Qqforged",
                                 "Qqtab\tname",
                                 # Invisible formatting characters (Unicode Cf).
                                 "Qqrtl\u202ename", "Qqiso\u2066name", "Qqzw\u200bname", "Qqbom\ufeffname",
                                 # Invisible fillers that are not Cf, and strike-through marks.
                                 "Qqcgj\u034fname", "Qqhf\u3164name", "Qqhcf\u115fname", "Qqhjf\u1160name",
                                 "Qqhw\uffa0name", "\u2800Qqbraille", "\u3164", "\u034f\u034f",
                                 "Q\u0336q\u0336strike", "Qqslash\u0338name", "\u0301Qqbare", "Qqspace \u0301mark"])
def test_one_refused_name_refuses_the_whole_request(client, db_session, c, bad):
    body = _names(("Qqfine One", "specialty"), ("Qqfine Two", "subspecialty"), (bad, "specialty"))
    resp = _post(client, c["priya"], body)
    assert resp.status_code == 400, resp.text
    assert "3" in resp.json()["detail"]
    for part in ("000-00-0000", "Qqbold", "Qqforged", "Qqtab", "Qqfine", "Qqrtl", "Qqiso", "Qqzw", "Qqbom",
                 "Qqcgj", "Qqhf", "Qqhcf", "Qqhjf", "Qqhw", "Qqbraille", "strike", "Qqslash", "Qqbare", "Qqspace"):
        assert part not in resp.text
    _nothing_written(db_session)


@pytest.mark.parametrize("name", ["Qqcaf\u00e9 Care", "Qqcafe\u0301 Care", "Qqni\u00f1o Care", "Qqnin\u0303o Care",
                                  "Qqm\u00fcller Care", "Qqmu\u0308ller Care", "Qq\u0110\u1ea1i Care"])
def test_real_names_with_accents_are_accepted(client, db_session, c, name):
    """Accents, precomposed or written decomposed (a letter then its combining mark), still pass."""
    resp = _post(client, c["priya"], _names((name, "specialty")))
    assert resp.status_code == 201, resp.text
    db_session.expire_all()
    assert db_session.query(TicketMessage).one().body == f"Specialty: {name}"


# --- a known name refuses with the standard data; a reserved name is just a request ---------------------------


@pytest.mark.parametrize("typed,expect_canonical", [("cardio", "Cardiology"), ("PT", "Physical Therapy"),
                                                    ("Cardiology", "Cardiology"), ("  CARDIOLOGY ", "Cardiology")])
def test_a_known_specialty_name_refuses_with_on_standard_list(client, db_session, c, typed, expect_canonical):
    body = _names(("Qqnew One", "subspecialty"), (typed, "specialty"))
    resp = _post(client, c["priya"], body)
    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "on_standard_list"
    assert len(detail["items"]) == 1
    item = detail["items"][0]
    vocab = vocabulary.load()
    entry = vocab.entry(item["key"])
    assert set(item) == {"index", "name", "key", "kind"}
    assert item["index"] == 1 and item["name"] == expect_canonical == entry.canonical
    assert item["kind"] == "specialty" == entry.kind
    # Standard data only: the whole answer is the code and the entry's own name, key and kind (never typed text).
    assert detail == {"code": "on_standard_list",
                      "items": [{"index": 1, "name": entry.canonical, "key": entry.key, "kind": entry.kind}]}
    assert "Qqnew" not in resp.text
    _nothing_written(db_session)


def test_a_known_tag_name_matches_on_the_tag_kinds(client, db_session, c):
    resp = _post(client, c["priya"], _names(("Qqnew", "specialty"), ("PT", "subspecialty"), ("cardio", "specialty")))
    assert resp.status_code == 400, resp.text
    items = resp.json()["detail"]["items"]
    assert [(i["index"], i["name"]) for i in items] == [(1, "Physical Therapy"), (2, "Cardiology")]
    assert items[0]["kind"] in vocabulary.TOKEN_KINDS and items[1]["kind"] == "specialty"
    _nothing_written(db_session)


@pytest.mark.usefixtures("filled_reserved_list")
def test_reserved_names_are_not_matched_and_go_as_requests(client, db_session, c):
    vocab = vocabulary.load()
    reserved = [(e.canonical, "specialty" if e.kind == "specialty" else "subspecialty")
                for e in vocab.entries if e.reserved]
    assert reserved
    sent = 0
    for start in range(0, len(reserved), 10):
        chunk = reserved[start:start + 10]
        resp = _post(client, c["maureen"], _names(*chunk))
        assert resp.status_code == 201, resp.text
        sent += resp.json()["names"]
    assert sent == len(reserved)


def test_a_joint_name_is_not_matched(client, db_session, c):
    vocab = vocabulary.load()
    joint = next(e for e in vocab.entries if e.rule == "joint" and not e.reserved)
    assert _post(client, c["priya"], _names((joint.canonical, joint.kind))).status_code == 201


# --- roles -------------------------------------------------------------------------------------------------------


def test_staff_may_send_names(client, db_session, any_clinic):
    resp = _post(client, any_clinic["dev"], {"kind": "specialty", "names": FIVE})
    assert resp.status_code == 201, resp.text
    db_session.expire_all()
    assert db_session.query(SupportTicket).one().user_id == any_clinic["dev"].id


def test_staff_text_is_403(client, db_session, any_clinic):
    resp = _post(client, any_clinic["dev"], {"kind": "specialty", "text": "Qqtext"})
    assert resp.status_code == 403, resp.text
    _nothing_written(db_session)


@pytest.mark.parametrize("body", [{"kind": "specialty", "names": FIVE}, {"kind": "specialty", "text": "Qqtext"}])
def test_lite_is_403_for_both_forms(client, db_session, any_clinic, body):
    assert _post(client, any_clinic["rosa"], body).status_code == 403
    _nothing_written(db_session)


@pytest.mark.parametrize("who", ["priya", "maureen"])
def test_steward_and_owner_send_both_forms(client, db_session, any_clinic, who):
    assert _post(client, any_clinic[who], {"kind": "specialty", "names": FIVE}).status_code == 201
    assert _post(client, any_clinic[who], {"kind": "specialty", "text": "Qqtext"}).status_code == 201
    db_session.expire_all()
    assert db_session.query(VendorRequest).count() == 2


def test_signed_out_is_refused(client, db_session, c):
    assert client.post(ROUTE, json={"kind": "specialty", "names": FIVE}).status_code in (401, 403)
    _nothing_written(db_session)


# --- the text form is unchanged ---------------------------------------------------------------------------------


def test_the_text_answer_has_no_names_key(client, db_session, c):
    resp = _post(client, c["priya"], {"kind": "town", "text": "Qqtown"})
    assert resp.status_code == 201
    assert set(resp.json()) == {"ticket_id", "ref", "kind"}


# --- tenancy -----------------------------------------------------------------------------------------------------


def test_the_ticket_and_row_belong_to_the_callers_clinic_only(client, db_session, c):
    other = clinic(db_session)
    resp = _post(client, c["dev"], {"kind": "specialty", "names": FIVE})
    assert resp.status_code == 201, resp.text
    tid = resp.json()["ticket_id"]
    db_session.expire_all()
    assert db_session.get(SupportTicket, tid).org_id == c["org"].id
    assert db_session.query(VendorRequest).one().org_id == c["org"].id
    assert client.get(f"/tickets/{tid}", headers=headers(other["maureen"])).status_code == 404
    for view in ("all", "triage"):
        assert tid not in client.get(f"/tickets?view={view}", headers=headers(other["maureen"])).text


def test_an_org_id_in_the_body_is_refused(client, db_session, c):
    other = clinic(db_session)
    body = {"kind": "specialty", "names": FIVE, "org_id": other["org"].id}
    assert _post(client, c["dev"], body).status_code in (400, 422)
    _nothing_written(db_session)
