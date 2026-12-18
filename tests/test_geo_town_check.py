"""`tools/geo_town_check.py --check`: a town row whose Census town sits in a county or state
that its own offices' region text contradicts. Read only; prints ids, codes and county names."""
import json
import os
import stat

import pytest
from sqlalchemy import text

import geo_town_check as g
from app.models import GeoCounty, GeoTown, Office, Organization, Town

PLANTED = "SYNTHETIC Planted Dermatology Office"


# ---- region_verdict (pure) -------------------------------------------------

@pytest.mark.parametrize("region,state,county,want", [
    ("Middlesex County (MA)", "MA", "Middlesex", "agree"),
    ("middlesex  county (ma)", "MA", "Middlesex", "agree"),
    ("Middlesex County (RI)", "MA", "Middlesex", "disagree"),
    ("Norfolk County (MA)", "MA", "Middlesex", "disagree"),
    ("Middlesex County", "MA", "Middlesex", "agree"),
    ("Washington County", "MA", "Middlesex", "disagree"),
    ("Massachusetts", "MA", "Middlesex", "agree"),
    ("Connecticut", "MA", "Middlesex", "disagree"),
    ("District of Columbia", "DC", "District of Columbia", "agree"),
    ("Capitol Planning Region (CT)", "CT", "Capitol", "agree"),
    ("Capitol Planning Region (CT)", "CT", "Naugatuck Valley", "disagree"),
    ("Middlesex County", "MA", "Middlesex County", "agree"),
    ("", "MA", "Middlesex", "unparsed"),
    ("   ", "MA", "Middlesex", "unparsed"),
    ("South Coast", "RI", "Washington", "unparsed"),
    (None, "RI", "Washington", "unparsed"),
])
def test_region_verdict(region, state, county, want):
    assert g.region_verdict(region, state, county) == want


def test_all_fifty_states_and_dc_are_in_the_table():
    assert len(g.STATE_NAMES) == 51
    assert g.STATE_NAMES["rhode island"] == "RI"
    assert g.STATE_NAMES["district of columbia"] == "DC"


# ---- findings / no_geoid (pure) --------------------------------------------

def _row(org="20de35dfAAAA", town=770, state="MA", county="Middlesex", office=1, region="Norfolk County (MA)"):
    return {"org_id": org, "town_id": town, "town_state": state, "town_county": county,
            "office_id": office, "region": region}


def test_one_finding_per_town_with_offices_and_texts():
    rows = [_row(office=3, region="Norfolk County (MA)"), _row(office=4, region="Norfolk County (MA)"),
            _row(office=5, region="Middlesex County (MA)"), _row(town=9, office=6, region="Massachusetts")]
    out = g.findings(rows)
    assert out == [{"org": "20de35df", "town_id": 770, "town_state": "MA", "town_county": "Middlesex",
                    "offices": [3, 4], "said": ["Norfolk County (MA)"]}]


def test_a_region_text_naming_another_county_is_a_finding():
    out = g.findings([_row(org="503536a2xx", town=134, office=11, region="Washington County")])
    assert len(out) == 1 and out[0]["town_id"] == 134 and out[0]["said"] == ["Washington County"]


def test_findings_sorted_by_org_then_town():
    rows = [_row(org="bbbbbbbb1", town=2, region="Connecticut"), _row(org="aaaaaaaa1", town=9, region="Connecticut"),
            _row(org="aaaaaaaa1", town=3, region="Connecticut")]
    assert [(f["org"], f["town_id"]) for f in g.findings(rows)] == [("aaaaaaaa", 3), ("aaaaaaaa", 9), ("bbbbbbbb", 2)]


def test_blank_and_agreeing_are_not_findings():
    assert g.findings([_row(region=""), _row(office=2, region="Massachusetts")]) == []


def test_no_geoid_counts():
    rows = [{"org_id": "aaaaaaaa1", "town_id": 1, "office_id": 10, "open": True},
            {"org_id": "aaaaaaaa1", "town_id": 1, "office_id": 11, "open": False},
            {"org_id": "aaaaaaaa1", "town_id": 2, "office_id": None, "open": False},
            {"org_id": "bbbbbbbb1", "town_id": 3, "office_id": 12, "open": True}]
    assert g.no_geoid(rows) == {"aaaaaaaa": {"towns": 2, "open_offices": 1, "office_ids": [10]},
                                "bbbbbbbb": {"towns": 1, "open_offices": 1, "office_ids": [12]}}


# ---- SQL ---------------------------------------------------------------------

def _world(db):
    org = Organization(name="Synthetic Clinic", slug="synthetic-geo")
    db.add(org)
    db.add_all([GeoCounty(id="25017", state="MA", name="Middlesex County"),
                GeoCounty(id="44009", state="RI", name="Washington County")])
    db.flush()
    db.add_all([GeoTown(geoid="2501772215", state="MA", name="Wakefield", display="Wakefield", label="Wakefield",
                        kind="town", county_id="25017")])
    db.flush()
    t_bad = Town(org_id=org.id, name="Wakefield", state="MA", geoid="2501772215")
    t_nogeo = Town(org_id=org.id, name="Nowhere", state="", geoid=None)
    t_off = Town(org_id=org.id, name="Old", state="", geoid=None, is_active=False)
    db.add_all([t_bad, t_nogeo, t_off])
    db.flush()

    def office(town, region, closed=False, name=PLANTED):
        o = Office(org_id=org.id, provider_name=name, town_id=town.id, region=region, is_closed=closed)
        db.add(o)
        db.flush()
        return o.id
    ids = {
        "bad": office(t_bad, "Washington County"),
        "closed": office(t_bad, "Connecticut", closed=True),
        "blank": office(t_bad, ""),
        "nogeo": office(t_nogeo, "Washington County"),
        "inactive": office(t_off, "Washington County"),
    }
    db.commit()
    return org, ids


def _run(db, monkeypatch, capsys, *args):
    monkeypatch.setattr(g, "_open_session", lambda a: db)
    rc = g.main(list(args))
    return rc, capsys.readouterr().out


def test_sql_finds_only_open_offices_on_active_geoid_towns(db_session, monkeypatch, capsys, tmp_path):
    org, ids = _world(db_session)
    org_key = org.id[:8]
    out_json = tmp_path / "geo.json"
    rc, out = _run(db_session, monkeypatch, capsys, "--check", "--json", str(out_json))
    assert rc == 1
    assert PLANTED not in out and "Nowhere" not in out and "Wakefield" not in out
    data = json.loads(out_json.read_text())
    assert PLANTED not in out_json.read_text()
    assert [f["offices"] for f in data["findings"]] == [[ids["bad"]]]
    assert data["findings"][0]["said"] == ["Washington County"]
    assert data["towns_checked"] == 1
    assert data["offices_checked"] == 2          # bad + blank; closed never counts
    assert data["unparsed"] == 1                 # blank
    assert data["no_geoid"][org_key] == {"towns": 1, "open_offices": 1, "office_ids": [ids["nogeo"]]}
    assert "checked_at" in data
    assert stat.S_IMODE(os.stat(out_json).st_mode) == 0o600


def test_org_filter_and_clean_exit(db_session, monkeypatch, capsys):
    _world(db_session)
    rc, out = _run(db_session, monkeypatch, capsys, "--check", "--org", "zzzzzzzz")
    assert rc == 0, out


def test_agreeing_office_is_clean(db_session, monkeypatch, capsys):
    org, ids = _world(db_session)
    db_session.execute(text("update offices set region='Middlesex County (MA)' where id=:i"), {"i": ids["bad"]})
    db_session.commit()
    rc, out = _run(db_session, monkeypatch, capsys, "--check")
    assert rc == 0, out


def test_usage_error_is_exit_2(capsys):
    assert g.main([]) == 2


def test_unreadable_database_is_exit_2(monkeypatch, capsys):
    def boom(a):
        raise RuntimeError("secret-host-name")
    monkeypatch.setattr(g, "_open_session", boom)
    assert g.main(["--check"]) == 2
    assert "secret-host-name" not in capsys.readouterr().out


def test_session_is_read_only(db_session):
    _world(db_session)
    g.begin_read_only(db_session)
    with pytest.raises(Exception):
        db_session.execute(text("update offices set region='x'"))
        db_session.flush()
    db_session.rollback()


def test_check_never_writes(db_session, monkeypatch, capsys):
    _world(db_session)
    before = db_session.execute(text("select count(*), group_concat(region) from offices")).fetchall()
    _run(db_session, monkeypatch, capsys, "--check")
    after = db_session.execute(text("select count(*), group_concat(region) from offices")).fetchall()
    assert before == after


def test_db_url_file_reads_the_database_url_line(tmp_path):
    f = tmp_path / "settings.txt"
    f.write_text("OTHER=1\nDATABASE_URL=\"sqlite:///x.db\"\n")
    assert g.read_url_file(str(f)) == "sqlite:///x.db"
    f.write_text("OTHER=1\n")
    with pytest.raises(ValueError):
        g.read_url_file(str(f))


# ---- CT planning regions and what counts as a name ----------------------------

@pytest.mark.parametrize("region,state,county,want", [
    # Since 2022 the reference files CT towns under planning regions; old county text is a state check only.
    ("Hartford County (CT)", "CT", "Capitol Planning Region", "agree"),
    ("Hartford County", "CT", "Capitol Planning Region", "agree"),
    ("hartford  county (ct)", "CT", "Capitol Planning Region", "agree"),
    ("Hartford County (MA)", "CT", "Capitol Planning Region", "disagree"),
    ("Capitol Planning Region (CT)", "CT", "Capitol Planning Region", "agree"),
    ("Naugatuck Valley Planning Region (CT)", "CT", "Capitol Planning Region", "disagree"),
    # A county-named town outside CT keeps the name check.
    ("Hartford County (CT)", "MA", "Middlesex County", "disagree"),
    ("Hartford County", "MA", "Middlesex County", "disagree"),
])
def test_ct_planning_region_towns(region, state, county, want):
    assert g.region_verdict(region, state, county) == want


@pytest.mark.parametrize("region", [
    "Call 2625550100 now County",
    "Washington County <script>",
    "Route 1/2 County",
    "Wash_ington County",
    ("N" * 41) + " County",
    "Washington",
    "washington",
])
def test_odd_names_and_a_bare_washington_are_unparsed(region):
    assert g.region_verdict(region, "RI", "Washington County") == "unparsed"


@pytest.mark.parametrize("region,want", [
    ("Washington County", "agree"),
    ("St. Mary's County", "disagree"),
    ("Prince George's-Upper County", "disagree"),
    ("Pennsylvania", "agree"),
])
def test_letters_spaces_and_dot_apostrophe_hyphen_still_parse(region, want):
    assert g.region_verdict(region, "PA", "Washington County") == want


def test_an_unparsed_odd_text_is_never_printed(db_session, monkeypatch, capsys, tmp_path):
    org, ids = _world(db_session)
    db_session.execute(text("update offices set region='Call 2625550100 now County' where id=:i"), {"i": ids["bad"]})
    db_session.commit()
    out_json = tmp_path / "geo.json"
    rc, out = _run(db_session, monkeypatch, capsys, "--check", "--json", str(out_json))
    assert rc == 0, out
    assert "2625550100" not in out and "2625550100" not in out_json.read_text()
