"""Offices on the map from their street addresses (app/map_places.py, docs/map.md).

Every test here uses saved or written answers; none reaches the geocoder (tests/no_live.py would refuse it). The
saved answer `tests/data/map_places/capitols-answer.csv` is the geocoder's own answer, as it came, to one file of
public buildings (a capitol or city hall in each state and DC, `capitols.csv`), sent once by
`tools/map_places_check.py --send`.
"""
from __future__ import annotations

import csv
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import map_places
from app.models import MapLookup, Office, OfficePoint, Organization, Town, UsageEvent

from .conftest import auth_headers

DATA = Path(__file__).resolve().parent / "data" / "map_places"
T0 = datetime(2026, 3, 2, 15, 0, tzinfo=timezone.utc)
MASTER = auth_headers("owner@example.org")


@pytest.fixture()
def lookups_allowed(monkeypatch):
    monkeypatch.setenv("ADDRESS_LOOKUPS", "1")


class Fake:
    """A geocoder stand-in: records every file it is sent and answers with `reply(rows)`."""

    def __init__(self, reply=None):
        self.files: list[list[list[str]]] = []
        self.forms: list[dict] = []
        self.headers: list[dict] = []
        self.reply = reply or self.match_all

    def __call__(self, url, data, file_bytes, headers, timeout):
        rows = list(csv.reader(file_bytes.decode("utf-8").splitlines()))
        self.files.append(rows)
        self.forms.append(dict(data))
        self.headers.append(dict(headers))
        return self.reply(rows)

    @staticmethod
    def line(row, status="Match", exact="Exact", street=None, town=None, state=None, zip5=None,
             lon=-89.4, lat=43.07):
        n, s, t, st, z = row
        if status != "Match":
            return f'"{n}","{s}, {t}, {st}, {z}","{status}"'
        matched = f"{(street or s).upper()}, {(town or t).upper()}, {state or st}, {zip5 or z}"
        return f'"{n}","{s}, {t}, {st}, {z}","Match","{exact}","{matched}","{lon},{lat}","1","L"'

    def match_all(self, rows):
        return 200, {"content-type": "text/plain"}, "\n".join(self.line(r, lon=-89.4 + i / 1000, lat=43.07)
                                                              for i, r in enumerate(rows))


def _town(db, org, name="Madison", state="WI"):
    town = db.query(Town).filter_by(org_id=org.id, name=name, state=state).first()
    if town is None:
        town = Town(org_id=org.id, name=name, state=state)
        db.add(town)
        db.flush()
    return town


def _office(db, org, name, street, town="Madison", state="WI", zip5="53703", **kw):
    t = _town(db, org, town, state) if town else None
    office = Office(org_id=org.id, provider_name=name, specialty="Cardiology", location=town or "",
                    town_id=t.id if t else None, address_line=street, postal_code=zip5, phone="608-555-0100",
                    fax="608-555-0101", **kw)
    db.add(office)
    db.commit()
    return office


def _turn_on(client):
    resp = client.put("/map/switch", json={"on": True}, headers=MASTER)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _point(db, office_id):
    db.expire_all()
    o = db.get(Office, office_id)
    return (o.lat, o.lon)


def _row(db, office_id) -> OfficePoint:
    db.expire_all()
    return db.get(OfficePoint, office_id)


# ── The address as it is sent ───────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("typed,sent", [
    ("100 Main St Suite 200", "100 Main St"),
    ("100 Main St, Ste. B", "100 Main St"),
    ("100 Main St #3", "100 Main St"),
    ("100 Main St, Unit 4A", "100 Main St"),
    ("100 Main St 2nd Floor", "100 Main St"),
    ("Suite 4, 100 Main St", "100 Main St"),
    ("100 Main St\nRoom 12", "100 Main St"),
    ("100 University Ave", "100 University Ave"),
    ("12 Unity Rd", "12 Unity Rd"),
    ("", ""),
])
def test_the_suite_or_unit_is_taken_off_before_sending(typed, sent):
    assert map_places.street_without_unit(typed) == sent


@pytest.mark.parametrize("street,town,state,zip5,problem", [
    ("100 Main St", "Madison", "WI", "53703", ""),
    ("", "Madison", "WI", "53703", "no_street"),
    ("PO Box 12", "Madison", "WI", "53703", "po_box"),
    ("P.O. Box 7", "Madison", "WI", "53703", "po_box"),
    ("Post Office Box 9", "Madison", "WI", "", "po_box"),
    ("100 Main St", "Madison", "", "53703", "no_state"),
    ("100 Main St", "", "WI", "", "no_town"),
    ("100 Main St", "", "WI", "53703", ""),
])
def test_an_address_that_cannot_be_sent_says_why(street, town, state, zip5, problem):
    assert map_places.address_of(street, town, zip5, town or None, state or None).problem() == problem


def test_the_town_is_sent_as_the_office_shows_it_not_the_census_places_own_name():
    a = map_places.address_of("415 S Beretania St", "Honolulu", "96813", "Urban Honolulu", "HI")
    assert (a.town, a.state) == ("Honolulu", "HI")
    assert map_places.address_of("1 Main St", "", "", "Boise City", "ID").town == "Boise City"


def test_a_typed_town_with_its_state_tail_is_read():
    a = map_places.address_of("1 Elm St", "Key West, FL", "33040-1234", None, None)
    assert (a.town, a.state, a.zip) == ("Key West", "FL", "33040")


def test_the_file_holds_only_a_row_number_street_town_state_and_zip(client, db_session, seeded, lookups_allowed):
    org = seeded["org"]
    _office(db_session, org, "Secretname Heart Group", "100 Main St Suite 200", website="https://secret.example")
    _turn_on(client)
    fake = Fake()
    map_places.run_pass(db_session, transport=fake, now=T0)
    assert len(fake.files) == 1
    sent = fake.files[0]
    assert all(len(r) == 5 for r in sent)
    assert ["1", "100 Main St", "Madison", "WI", "53703"] in sent
    text = repr(fake.files) + repr(fake.forms) + repr(fake.headers)
    for secret in ("Secretname", "Synthetic", "555", "secret.example", "Suite", "Cardiology", "owner@"):
        assert secret not in text
    assert fake.forms[0] == {"benchmark": "Public_AR_Current"}
    assert fake.headers[0] == {"User-Agent": map_places.USER_AGENT}
    # The row number is the line in this file, never an office id.
    office_ids = {str(o.id) for o in db_session.query(Office)}
    assert [r[0] for r in sent] == [str(n) for n in range(1, len(sent) + 1)]
    assert len(sent) < 3 or [r[0] for r in sent] != sorted(office_ids)


# ── Nothing is sent before the switch, or when the server forbids it ────────────────────────────────────────────


def test_nothing_is_sent_before_a_master_turns_the_map_on(client, db_session, seeded, lookups_allowed):
    org = seeded["org"]
    _office(db_session, org, "Ashby Cardiology", "100 Main St")
    fake = Fake()
    map_places.run_pass(db_session, transport=fake, now=T0)
    # Turned on by the admin command alone (map_view), no Master's switch: still nothing is sent.
    db_session.get(Organization, org.id).map_view = True
    db_session.commit()
    map_places.run_pass(db_session, transport=fake, now=T0)
    assert fake.files == [] and db_session.query(OfficePoint).count() == 0


def test_the_server_setting_turns_every_lookup_off(client, db_session, seeded, monkeypatch):
    monkeypatch.setenv("ADDRESS_LOOKUPS", "1")
    _office(db_session, seeded["org"], "Ashby Cardiology", "100 Main St")
    _turn_on(client)
    monkeypatch.setenv("ADDRESS_LOOKUPS", "0")
    fake = Fake()
    assert map_places.run_pass(db_session, transport=fake, now=T0)["sent"] == 0
    assert fake.files == []
    state = client.get("/map/places", headers=MASTER).json()
    assert state["map_on"] and state["lookups_on"] and state["lookups_allowed"] is False


def test_turning_the_map_off_stops_the_lookups(client, db_session, seeded, lookups_allowed):
    _office(db_session, seeded["org"], "Ashby Cardiology", "100 Main St")
    _turn_on(client)
    assert client.put("/map/switch", json={"on": False}, headers=MASTER).json()["map_on"] is False
    fake = Fake()
    map_places.run_pass(db_session, transport=fake, now=T0)
    assert fake.files == []


# ── The switch ──────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("role", ["lite", "staff", "steward"])
def test_only_a_master_reads_or_turns_the_switch(client, role):
    headers = auth_headers(f"{role}@example.org")
    assert client.get("/map/places", headers=headers).status_code == 403
    assert client.put("/map/switch", json={"on": True}, headers=headers).status_code == 403


def test_the_switch_names_nothing_else(client):
    assert client.put("/map/switch", json={"on": True, "org_id": "x"}, headers=MASTER).status_code == 422


def test_the_switch_turns_the_map_on_and_records_it_once(client, db_session, seeded, lookups_allowed):
    assert client.get("/me", headers=MASTER).json()["map_view"] is False
    state = _turn_on(client)
    assert state["map_on"] and state["lookups_on"] and state["lookups_allowed"]
    assert client.get("/me", headers=MASTER).json()["map_view"] is True
    assert client.get("/offices/points", headers=MASTER).status_code == 200
    _turn_on(client)  # again: nothing changes, nothing more is recorded
    rows = db_session.query(UsageEvent).filter_by(event_type=map_places.AUDIT_EVENT).all()
    assert len(rows) == 1
    assert rows[0].details == {"map_view": True, "was": False, "lookups": True, "source": "app"}
    assert rows[0].user_id == seeded["users"]["owner"].id


def test_the_switch_reaches_only_the_masters_own_clinic(client, db_session, tenant_pair, lookups_allowed):
    a, b = tenant_pair["a"]["org"], tenant_pair["b"]["org"]
    _office(db_session, a, "Alpha Unplaceable", "", zip5="")
    _office(db_session, b, "Bravo Unplaceable", "", zip5="")
    _turn_on(client)
    db_session.expire_all()
    assert db_session.get(Organization, a.id).map_view is True
    assert db_session.get(Organization, b.id).map_view is False
    assert db_session.get(MapLookup, b.id) is None
    map_places.run_pass(db_session, transport=Fake(), now=T0)
    body = client.get("/map/places", headers=MASTER).text
    assert "Alpha Unplaceable" in body and "Bravo Unplaceable" not in body
    b_master = auth_headers("owner@second-tenant.example.org")
    b_state = client.get("/map/places", headers=b_master).json()
    assert b_state["map_on"] is False and "Alpha" not in repr(b_state)
    assert db_session.query(OfficePoint).filter_by(org_id=b.id).count() == 0


# ── A placed office, and the counts the page shows ──────────────────────────────────────────────────────────────


def test_offices_are_placed_and_counted_with_the_rest_listed_by_reason(client, db_session, seeded,
                                                                        lookups_allowed):
    org = seeded["org"]
    good = _office(db_session, org, "Ashby Cardiology", "100 Main St Suite 2")
    pobox = _office(db_session, org, "Boxed Clinic", "PO Box 44")
    nomatch = _office(db_session, org, "Nowhere Clinic", "9999 Invented Way")
    _turn_on(client)

    def reply(rows):
        lines = [Fake.line(r, status="No_Match") if "Invented" in r[1] else Fake.line(r) for r in rows]
        return 200, {}, "\n".join(lines)

    totals = map_places.run_pass(db_session, transport=Fake(reply), now=T0)
    assert totals["placed"] == 1 and totals["unplaced"] == 1
    assert _point(db_session, good.id) == (43.07, -89.4)
    assert _row(db_session, good.id).source == "census"
    assert _point(db_session, pobox.id) == (None, None) and _row(db_session, pobox.id).reason == "po_box"
    assert _row(db_session, nomatch.id).reason == "no_match"
    state = client.get("/map/places", headers=MASTER).json()
    # The seeded two offices have no street: they are listed too.
    assert state["offices"] == 5 and state["placed"] == 1 and state["cannot_place"] == 4 and state["waiting"] == 0
    assert state["sources"] == {"census": 1, "directory": 0, "person": 0}
    reasons = {g["reason"]: g for g in state["reasons"]}
    assert reasons["po_box"]["offices"] == [{"id": pobox.id, "name": "Boxed Clinic", "town": "Madison",
                                             "suggestion": None}]
    assert reasons["po_box"]["label"] == "A PO box, not a street address"
    assert reasons["no_street"]["count"] == 2
    # The page never carries a point.
    assert "43.07" not in client.get("/map/places", headers=MASTER).text


def test_a_point_from_a_directory_source_is_kept_and_never_asked_for(client, db_session, seeded, lookups_allowed):
    office = _office(db_session, seeded["org"], "Sourced Clinic", "100 Main St")
    office.lat, office.lon = 43.1, -89.3
    db_session.commit()
    _turn_on(client)
    fake = Fake()
    map_places.run_pass(db_session, transport=fake, now=T0)
    assert all("100 Main St" not in repr(f) for f in fake.files)
    assert _row(db_session, office.id).source == "directory"
    # Its address changes: the better point stays and nothing is asked.
    db_session.get(Office, office.id).address_line = "200 Main St"
    db_session.commit()
    map_places.run_pass(db_session, transport=fake, now=T0 + timedelta(minutes=1))
    assert _point(db_session, office.id) == (43.1, -89.3) and _row(db_session, office.id).source == "directory"
    assert all("200 Main St" not in repr(f) for f in fake.files)


def test_a_person_placed_point_stays_when_the_address_changes(client, db_session, seeded, lookups_allowed):
    office = _office(db_session, seeded["org"], "Hand Placed", "100 Main St")
    _turn_on(client)
    map_places.run_pass(db_session, transport=Fake(), now=T0)
    row = _row(db_session, office.id)
    row.source = "person"
    db_session.get(Office, office.id).lat = 43.2
    db_session.commit()
    db_session.get(Office, office.id).address_line = "300 Main St"
    db_session.commit()
    fake = Fake()
    map_places.run_pass(db_session, transport=fake, now=T0 + timedelta(minutes=1))
    assert fake.files == [] and _point(db_session, office.id)[0] == 43.2


def test_a_changed_address_clears_a_census_point_and_asks_again(client, db_session, seeded, lookups_allowed):
    office = _office(db_session, seeded["org"], "Moving Clinic", "100 Main St")
    _turn_on(client)
    map_places.run_pass(db_session, transport=Fake(), now=T0)
    assert _point(db_session, office.id) == (43.07, -89.4)
    db_session.get(Office, office.id).address_line = "250 State St"
    db_session.commit()
    map_places.reconcile(db_session, seeded["org"].id, T0 + timedelta(minutes=1))
    assert _point(db_session, office.id) == (None, None) and _row(db_session, office.id).status == "waiting"
    fake = Fake(lambda rows: (200, {}, "\n".join(Fake.line(r, lat=43.08, lon=-89.39) for r in rows)))
    map_places.run_pass(db_session, transport=fake, now=T0 + timedelta(minutes=2))
    assert ["1", "250 State St", "Madison", "WI", "53703"] in fake.files[0]
    assert _point(db_session, office.id) == (43.08, -89.39)


def test_a_point_does_not_count_as_a_persons_edit(client, db_session, seeded, lookups_allowed):
    office = _office(db_session, seeded["org"], "Stamped Clinic", "100 Main St")
    db_session.expire_all()
    before = db_session.get(Office, office.id).updated_at
    _turn_on(client)
    map_places.run_pass(db_session, transport=Fake(), now=T0)
    db_session.expire_all()
    o = db_session.get(Office, office.id)
    assert o.lat is not None and o.updated_at == before and o.touched_at is None


def test_a_closed_office_is_never_sent(client, db_session, seeded, lookups_allowed):
    _office(db_session, seeded["org"], "Closed Clinic", "100 Main St", is_closed=True)
    _turn_on(client)
    fake = Fake()
    map_places.run_pass(db_session, transport=fake, now=T0)
    assert fake.files == []


# ── What is believed ────────────────────────────────────────────────────────────────────────────────────────────


A = map_places.Address(street="100 Main St", town="Madison", state="WI", zip="53703")


@pytest.mark.parametrize("answer,expected", [
    (map_places.Answer("Match", "100 MAIN ST, MADISON, WI, 53703", True, 43.0, -89.0), ("placed", "")),
    (map_places.Answer("Match", "100 MAIN ST, MADISON, WI, 53704", True, 43.0, -89.0), ("placed", "")),
    (map_places.Answer("Match", "100 MAIN ST, MONONA, WI, 53703", True, 43.0, -89.0), ("placed", "")),
    (map_places.Answer("Match", "100 MAIN ST, MONONA, WI, 53716", True, 43.0, -89.0), ("unplaced", "zip_differs")),
    (map_places.Answer("Match", "100 MAIN ST, MADISON, IL, 53703", True, 43.0, -89.0), ("unplaced", "disagrees")),
    (map_places.Answer("Match", "100 MAIN ST, MADISON, WI, 53703", False, 43.0, -89.0), ("placed", "")),
    (map_places.Answer("Match", "100 MAIN ST, MADISON, WI, 53711", False, 43.0, -89.0), ("unplaced", "zip_differs")),
    (map_places.Answer("Match", "garbled", True, 43.0, -89.0), ("unplaced", "disagrees")),
    (map_places.Answer("Tie"), ("unplaced", "tie")),
    (map_places.Answer("No_Match"), ("unplaced", "no_match")),
])
def test_a_point_is_believed_only_with_one_match_in_the_same_state_and_zip_or_town(answer, expected):
    assert map_places.judge(A, answer) == expected


def test_saint_and_st_are_one_town():
    a = map_places.Address(street="75 Main St", town="Saint Paul", state="MN", zip="")
    ans = map_places.Answer("Match", "75 MAIN ST, ST PAUL, MN, 55155", True, 44.9, -93.1)
    assert map_places.judge(a, ans) == ("placed", "")


def _metres(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 2 * 6_371_008.8 * math.asin(math.sqrt(a))


def test_the_saved_answer_for_public_buildings_places_each_in_its_state_within_500_m_or_not_at_all():
    """The real geocoder's answer for a capitol or city hall in every state and DC. The known points are their
    Wikidata coordinates. Two near matches in it ("1007 E Grand Ave", Des Moines; "24 Beacon St", Boston) are on a
    street of the same name kilometers away, with another ZIP: the rule leaves them unplaced."""
    with (DATA / "capitols.csv").open(encoding="utf-8") as f:
        items = list(csv.DictReader(f))
    answers = map_places.parse_answer((DATA / "capitols-answer.csv").read_text(encoding="utf-8"))
    assert len(items) == 51 and len(answers) == 51
    placed = 0
    for n, b in enumerate(items, start=1):
        a = map_places.Address(street=b["street"], town=b["town"], state=b["state"], zip=b["zip"])
        status, _reason = map_places.judge(a, answers[n])
        if status == "placed":
            placed += 1
            assert answers[n].matched.split(",")[-2].strip() == b["state"]
            assert _metres(float(b["lat"]), float(b["lon"]), answers[n].lat, answers[n].lon) <= 500, b["building"]
    assert placed == 41
    assert map_places.judge(map_places.Address("1007 E Grand Ave", "Des Moines", "IA", "50319"),
                            answers[16]) == ("unplaced", "zip_differs")
    assert map_places.judge(map_places.Address("24 Beacon St", "Boston", "MA", "02133"),
                            answers[22]) == ("unplaced", "zip_differs")
    # Each is kept as a suggestion a person may take, in the words an address is written in; never a pin.
    assert map_places.suggestion(map_places.Address("24 Beacon St", "Boston", "MA", "02133"),
                                 answers[22])[0] == "24 Beacon St, Boston, MA 02136"


# ── Failures: nothing is lost, nothing is made up, the wait grows ───────────────────────────────────────────────


def _one_waiting(client, db_session, seeded):
    office = _office(db_session, seeded["org"], "Patient Clinic", "100 Main St")
    _turn_on(client)
    return office


def _raise(kind, wait=None):
    def transport(*_a):
        raise map_places.LookupFailed(kind, wait)
    return transport


def test_a_timeout_leaves_the_office_listed_and_waiting_and_the_page_says_so(client, db_session, seeded,
                                                                              lookups_allowed):
    office = _one_waiting(client, db_session, seeded)
    totals = map_places.run_pass(db_session, transport=_raise("unreachable"), now=T0)
    assert totals["unanswered"] == 1
    row = _row(db_session, office.id)
    assert row.status == "waiting" and row.attempts == 1 and row.claim is None
    assert map_places._aware(row.next_try_at) == T0 + timedelta(minutes=1)
    state = client.get("/map/places", headers=MASTER).json()
    assert state["waiting"] == 1 and state["problem"]["kind"] == "unreachable"
    assert "did not answer" in state["problem"]["sentence"]
    assert client.get("/offices", headers=MASTER).status_code == 200


def test_the_real_client_turns_a_timeout_into_a_wait(monkeypatch):
    import httpx

    def boom(*_a, **_k):
        raise httpx.ReadTimeout("slow")
    monkeypatch.setattr(httpx, "post", boom)
    with pytest.raises(map_places.LookupFailed) as caught:
        map_places._httpx_transport("https://geocoding.invalid/x", {}, b"", {}, 5)
    assert caught.value.kind == "unreachable"


def test_waits_grow_and_nothing_is_sent_before_the_next_try(client, db_session, seeded, lookups_allowed):
    office = _one_waiting(client, db_session, seeded)
    now = T0
    waits = []
    for _ in range(4):
        map_places.run_pass(db_session, transport=_raise("unreachable"), now=now)
        nxt = map_places._aware(_row(db_session, office.id).next_try_at)
        waits.append(nxt - now)
        early = Fake()
        map_places.run_pass(db_session, transport=early, now=nxt - timedelta(seconds=1))
        assert early.files == []
        now = nxt
    assert waits == [timedelta(minutes=1), timedelta(minutes=2), timedelta(minutes=4), timedelta(minutes=8)]
    map_places.run_pass(db_session, transport=Fake(), now=now)
    assert _point(db_session, office.id) == (43.07, -89.4)
    assert client.get("/map/places", headers=MASTER).json()["problem"] is None


def test_retry_after_is_obeyed(client, db_session, seeded, lookups_allowed):
    office = _one_waiting(client, db_session, seeded)
    busy = Fake(lambda rows: (429, {"retry-after": "900"}, "slow down"))
    map_places.run_pass(db_session, transport=busy, now=T0)
    assert map_places._aware(_row(db_session, office.id).next_try_at) == T0 + timedelta(seconds=900)
    assert client.get("/map/places", headers=MASTER).json()["problem"]["kind"] == "busy"
    again = Fake()
    map_places.run_pass(db_session, transport=again, now=T0 + timedelta(seconds=899))
    assert again.files == []
    map_places.run_pass(db_session, transport=again, now=T0 + timedelta(seconds=900))
    assert len(again.files) == 1


def test_retry_after_as_a_date_and_its_ceiling():
    assert map_places.retry_after("Mon, 02 Mar 2026 15:10:00 GMT", T0) == timedelta(minutes=10)
    assert map_places.retry_after("999999999", T0) == timedelta(days=1)
    assert map_places.retry_after("soon", T0) is None and map_places.retry_after(None, T0) is None


@pytest.mark.parametrize("status,headers,body,kind", [
    (200, {"content-type": "text/html"}, "<html><body>Service unavailable</body></html>", "bad_answer"),
    (200, {"content-type": "text/plain"}, "<!DOCTYPE html><html></html>", "bad_answer"),
    (200, {}, "", "bad_answer"),
    (200, {}, "nothing,that,reads\n", "bad_answer"),
    (503, {}, "down", "busy"),
    (502, {}, "bad gateway", "unreachable"),
    (403, {}, "no", "refused"),
])
def test_an_answer_that_is_not_rows_places_nothing(client, db_session, seeded, lookups_allowed, status, headers,
                                                   body, kind):
    office = _one_waiting(client, db_session, seeded)
    map_places.run_pass(db_session, transport=Fake(lambda rows: (status, headers, body)), now=T0)
    assert _point(db_session, office.id) == (None, None)
    row = _row(db_session, office.id)
    assert row.status == "waiting" and row.attempts == 1
    assert client.get("/map/places", headers=MASTER).json()["problem"]["kind"] == kind


def test_half_a_batch_keeps_the_answers_and_asks_again_for_the_rest(client, db_session, seeded, lookups_allowed):
    offices = [_office(db_session, seeded["org"], f"Clinic {i}", f"{100 + i} Main St") for i in range(4)]
    _turn_on(client)
    half = Fake(lambda rows: (200, {}, "\n".join(Fake.line(r) for r in rows[:2])))
    totals = map_places.run_pass(db_session, transport=half, now=T0)
    assert totals["placed"] == 2 and totals["unanswered"] == 2
    statuses = [_row(db_session, o.id).status for o in offices]
    assert statuses == ["placed", "placed", "waiting", "waiting"]
    assert client.get("/map/places", headers=MASTER).json()["problem"]["kind"] == "partial"
    rest = Fake()
    map_places.run_pass(db_session, transport=rest, now=T0 + timedelta(minutes=1))
    assert [r[1] for r in rest.files[0]] == ["102 Main St", "103 Main St"]
    assert all(_row(db_session, o.id).status == "placed" for o in offices)


def test_a_tie_and_a_wrong_state_are_counted_never_placed(client, db_session, seeded, lookups_allowed):
    tie = _office(db_session, seeded["org"], "Tied Clinic", "1 Twin St")
    wrong = _office(db_session, seeded["org"], "Wrong State Clinic", "2 Border Rd")
    _turn_on(client)

    def reply(rows):
        return 200, {}, "\n".join(Fake.line(r, status="Tie") if "Twin" in r[1] else Fake.line(r, state="IL")
                                  for r in rows)
    map_places.run_pass(db_session, transport=Fake(reply), now=T0)
    assert (_row(db_session, tie.id).reason, _row(db_session, wrong.id).reason) == ("tie", "disagrees")
    assert _point(db_session, tie.id) == (None, None) == _point(db_session, wrong.id)


def test_a_restart_in_the_middle_sends_the_rows_again_once_the_claim_lapses(client, db_session, seeded,
                                                                             lookups_allowed):
    office = _one_waiting(client, db_session, seeded)
    org_id = seeded["org"].id
    map_places.reconcile(db_session, org_id, T0)
    taken = map_places.claim(db_session, org_id, T0)
    assert [r[0] for r in taken.rows] == [office.id]
    # The process stops here: the file was sent, nothing was recorded.
    other = Fake()
    map_places.run_pass(db_session, transport=other, now=T0 + timedelta(minutes=5))
    assert other.files == []  # the claim still holds: not sent twice
    map_places.run_pass(db_session, transport=other, now=T0 + map_places.lease() + timedelta(seconds=1))
    assert len(other.files) == 1 and _point(db_session, office.id) == (43.07, -89.4)


def test_two_processes_never_take_the_same_rows(client, db_session, seeded, lookups_allowed):
    for i in range(3):
        _office(db_session, seeded["org"], f"Clinic {i}", f"{10 + i} Main St")
    _turn_on(client)
    org_id = seeded["org"].id
    map_places.reconcile(db_session, org_id, T0)
    first = map_places.claim(db_session, org_id, T0, limit=2)
    second = map_places.claim(db_session, org_id, T0)
    assert len(first.rows) == 2 and len(second.rows) == 1
    assert not {r[0] for r in first.rows} & {r[0] for r in second.rows}
    assert map_places.claim(db_session, org_id, T0).rows == []


def test_an_answer_for_an_address_changed_while_it_was_out_is_dropped(client, db_session, seeded,
                                                                       lookups_allowed):
    office = _one_waiting(client, db_session, seeded)
    org_id = seeded["org"].id
    map_places.reconcile(db_session, org_id, T0)
    taken = map_places.claim(db_session, org_id, T0)
    db_session.get(Office, office.id).address_line = "77 Other St"
    db_session.commit()
    map_places.reconcile(db_session, org_id, T0)
    answers = map_places.parse_answer(Fake().match_all([["1", "100 Main St", "Madison", "WI", "53703"]])[2])
    assert map_places.record(db_session, taken, answers, T0)["placed"] == 0
    assert _point(db_session, office.id) == (None, None) and _row(db_session, office.id).status == "waiting"


def test_a_batch_never_holds_more_than_the_service_takes(monkeypatch):
    monkeypatch.setenv("ADDRESS_LOOKUP_BATCH", "50000")
    assert map_places.batch_size() == 10_000
    monkeypatch.setenv("ADDRESS_LOOKUP_BATCH", "0")
    assert map_places.batch_size() == 1


def test_the_page_lists_an_office_removed_by_an_undo_no_more(client, db_session, seeded, lookups_allowed):
    """A row of office_points goes with its office (the undo of a load removes it with the office's links)."""
    from app import snapshots

    assert "office_points" in snapshots._SEED_LINK_TABLES
    office = _one_waiting(client, db_session, seeded)
    map_places.run_pass(db_session, transport=Fake(), now=T0)
    db_session.delete(db_session.get(Office, office.id))
    db_session.commit()
    assert db_session.query(OfficePoint).filter_by(office_id=office.id).count() == 0

