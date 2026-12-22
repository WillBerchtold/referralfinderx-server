"""
Mechanical proof that one organization's identifiers reach nothing of another's.

With more than one clinic in the same database, every route's org scoping is
what keeps one clinic's rows from another. This module proves that boundary
route by route rather than asserting it.

It is the tenant counterpart to tools/route_audit.py. That script walks `app.routes`
and proves every route carries an authorization guard; this walks the same
route table and proves every route carries a tenant one. Both work the same way
and for the same reason: a hand-maintained list of routes is a snapshot of what
somebody believed on the day, and it rots silently the moment a route is added.

Every route the application serves must appear in exactly one of four tables:

    OBJECT_ROUTES   an object id in the path -- the other tenant's id must 404
    LIST_ROUTES     returns rows -- the other tenant's rows must not be among them
    VALUE_ROUTES    the path parameter is a vocabulary term, not an object id
    ALLOW_LISTED    tenancy does not apply, with a reason recorded per entry

`test_every_route_declares_its_tenant_story` fails if a live route is in none of
them, or if a table names a route that no longer exists. That is the point of
the design: a new surface cannot ship until somebody has said what its tenant
story is.

Nine test modules already carry cross-org cases for individual routes. Those
stay: they check behavior this walk cannot see (that a bulk request is refused
outright rather than narrowed, that a rejected ticket answers 404 and not 403).
What was missing was coverage that cannot be forgotten -- a route added next
month is covered here whether or not anyone remembers to write a test for it.

One limit, stated because it is easy to read this file as proving more than it
does: on the private tables -- notes, saved filters, notifications -- the
owner check and the tenant check cannot be told apart from outside. An account
belongs to one organization, so there is no caller for whom the first passes
and the second still has work to do. Removing the office join from GET /notes
fails nothing here. See TENANCY.md.
"""
import re
from datetime import date, datetime, timezone

import pytest

# Reused rather than reimplemented so both audits enumerate identically. An
# included router is wrapped rather than spliced into `app.routes`, so a plain
# iteration sees a handful of routes and misses the rest; if that flattening
# ever changes, the guard audit and this one change together.
from route_audit import _FRAMEWORK_MODULES, _endpoint_routes

from app.main import app
from app.models import (
    CoreMatch,
    DirectoryGroup,
    Facility,
    Office,
    OfficeAlias,
    OfficeScheduledClosure,  # a tenant table of its own
    OfficeSpecialty,
    Practice,
    PracticeSpecialty,
    Provider,
    ProviderSpecialty,
    Region,  # one marked area per side
    Specialty,
    Subspecialty,
    SubspecialtySpecialty,
    Team,
    TeamMember,
    TicketRoute,
)

from .conftest import MARKER_A, MARKER_B, auth_headers

# The highest role in each organization. Every object route is probed by the
# caller with the widest reach that can get to it, because a narrower role can
# be refused by its own role check and prove nothing about tenancy.
OWNER_A = auth_headers("owner@example.org")
OWNER_B = auth_headers("owner@second-tenant.example.org")

_PATH_PARAM = re.compile(r"\{([a-z_]+)\}")


@pytest.fixture()
def tenant_pair(db_session, tenant_pair):
    """Overrides tests/conftest.py's `tenant_pair` for this whole file, by
    name (the same pattern `client` above uses), adding one marked
    DirectoryGroup, Facility and Provider per side for the three directory
    object routes (GET /directory/groups/{id},
    /directory/places/{id}, /directory/people/{id} -- the fourth,
    /directory/offices/{office_id}, reuses the "office" key already there),

    Deliberately *not* added to tests/conftest.py's `_seed_tenant`, which
    other test modules share and which should stay the smallest tenant they
    need. This override reaches every test in this module (the pattern pytest
    documents for a same-named fixture) without touching the shared one."""
    for bundle in tenant_pair.values():
        marker = bundle["marker"]
        group = DirectoryGroup(org_id=bundle["org"].id, name=f"{marker} Health System")
        db_session.add(group)
        db_session.flush()
        facility = Facility(
            org_id=bundle["org"].id, group_id=group.id,
            name=f"{marker} Building", address_line=f"{marker} Address",
        )
        provider = Provider(org_id=bundle["org"].id, full_name=f"{marker} Provider")
        db_session.add_all([facility, provider])
        db_session.flush()
        bundle["group"], bundle["facility"], bundle["provider"] = group, facility, provider
        # One marked team per side with its Basic account on
        # it (so it can work tickets), and the `question` route pointing at it,
        # for the team routes below. Kept here for the same reason as the
        # directory rows above: tests/conftest.py's `_seed_tenant` is shared.
        # Both clinics then act on teams: their Lite/Basic/Advanced accounts
        # without a team act as Lite, which no probe below depends on (every
        # probe is made by each side's Master).
        team = Team(org_id=bundle["org"].id, kind="team", name=f"{marker} Referrals", description="",
                    ceiling="staff")
        db_session.add(team)
        db_session.flush()
        db_session.add(TeamMember(org_id=bundle["org"].id, team_id=team.id, user_id=bundle["users"]["staff"].id,
                                  team_kind="team"))
        db_session.add(TicketRoute(org_id=bundle["org"].id, category="question", team_id=team.id))
        bundle["team"] = team
        # Three more tenant tables, one marked row set per side, so every list
        # route above is walked with them present.
        # office_specialties: the office's main link to its marked specialty
        # plus a second, link-only specialty (found only through the link);
        # office_aliases: a marked former name (found only through the alias);
        # core_matches: an ids-only crosswalk row (no route reads it at all).
        linked = Specialty(org_id=bundle["org"].id, name=f"{marker} Linked Pulmonology")
        db_session.add(linked)
        db_session.flush()
        db_session.add_all([
            OfficeSpecialty(org_id=bundle["org"].id, office_id=bundle["office"].id,
                            specialty_id=bundle["specialty"].id, is_main=True, position=0),
            OfficeSpecialty(org_id=bundle["org"].id, office_id=bundle["office"].id,
                            specialty_id=linked.id, is_main=False, position=1),
        ])
        alias = OfficeAlias(org_id=bundle["org"].id, office_id=bundle["office"].id,
                            alias=f"{marker} Former Practice", kind="clinic_name")
        match = CoreMatch(org_id=bundle["org"].id, level="office", row_id=bundle["office"].id,
                          core_row_id=None, method="", confidence="none", status="unmatched")
        db_session.add_all([alias, match])
        db_session.flush()
        bundle["linked_specialty"], bundle["office_alias"], bundle["core_match"] = linked, alias, match
        # One marked row set per side in each of the three specialty link
        # tables, so every list route below is walked with
        # them present: the practice's and the provider's main link to their
        # marked specialty plus a second, link-only specialty, and the same
        # pair on the seeded marked subspecialty row (reused, not added: a
        # subspecialty added after the seeded snapshot would be dropped by an
        # Undo restore while its links still point at it).
        practice = Practice(org_id=bundle["org"].id, group_id=group.id, name=f"{marker} Practice",
                            specialty_id=bundle["specialty"].id)
        db_session.add(practice)
        db_session.flush()
        link_sub = bundle["subspecialty"]
        db_session.add_all([
            PracticeSpecialty(org_id=bundle["org"].id, practice_id=practice.id,
                              specialty_id=bundle["specialty"].id, is_main=True, position=0),
            PracticeSpecialty(org_id=bundle["org"].id, practice_id=practice.id,
                              specialty_id=linked.id, is_main=False, position=1),
            ProviderSpecialty(org_id=bundle["org"].id, provider_id=provider.id,
                              specialty_id=bundle["specialty"].id, is_main=True, position=0),
            ProviderSpecialty(org_id=bundle["org"].id, provider_id=provider.id,
                              specialty_id=linked.id, is_main=False, position=1),
            SubspecialtySpecialty(org_id=bundle["org"].id, subspecialty_id=link_sub.id,
                                  specialty_id=bundle["specialty"].id, is_main=True, position=0),
            SubspecialtySpecialty(org_id=bundle["org"].id, subspecialty_id=link_sub.id,
                                  specialty_id=linked.id, is_main=False, position=1),
        ])
        db_session.flush()
        bundle["practice"] = practice
        # One marked area (a regions row) per side, for /catalog/areas.
        area = Region(org_id=bundle["org"].id, name=f"{marker} Area")
        db_session.add(area)
        db_session.flush()
        bundle["area"] = area
        # One marked open office per side with a closing day (the row is ids and a
        # date only), so every office list and record route is walked with a scheduled closure present. Its own
        # office, not "office", which other probes here close.
        closing = Office(org_id=bundle["org"].id, provider_name=f"{marker} Closing Clinic",
                         specialty=f"{marker} Cardiology", location=f"{marker}ville")
        db_session.add(closing)
        db_session.flush()
        db_session.add(OfficeScheduledClosure(
            office_id=closing.id, org_id=bundle["org"].id, effective_on=date(2027, 1, 15),
            approved_by_id=bundle["users"]["steward"].id, approved_at=datetime(2026, 10, 28, tzinfo=timezone.utc)))
        db_session.flush()
        bundle["scheduled_office"] = closing
    db_session.commit()
    return tenant_pair


# ─── The four tables ─────────────────────────────────────────────────────────

# (method, path) -> (bundle key whose id fills the path parameter, request body)
#
# A body of None sends none; `{}` sends an empty JSON object. The bodies are
# here because a missing required field answers 422, and a 422 would mask
# whatever the route would have said about the id.
OBJECT_ROUTES = {
    ("DELETE", "/catalog/custom-columns/{column_id}"): ("column", None),
    ("PATCH", "/catalog/insurance-plans/{plan_id}"): ("plan", {"hidden": True}),
    # The clinic's own areas.
    ("PATCH", "/catalog/areas/{area_id}"): ("area", {"name": "Probe"}),
    ("DELETE", "/catalog/areas/{area_id}"): ("area", None),

    ("POST", "/change-requests/{request_id}/approve"): ("pending_request", {}),
    ("POST", "/change-requests/{request_id}/reject"): ("pending_request", {"reason": "probe"}),
    ("POST", "/change-requests/{request_id}/withdraw"): ("pending_request", None),

    # The four directory object routes. GET /directory/offices/{office_id} reuses the
    # "office" row every other office route above probes; the other three
    # read a fresh directory_groups/facilities/providers row each, scoped by
    # org_id only, added by this file's own `tenant_pair` override above.
    ("GET", "/directory/groups/{group_id}"): ("group", None),
    ("GET", "/directory/places/{facility_id}"): ("facility", None),
    ("GET", "/directory/people/{provider_id}"): ("provider", None),
    ("GET", "/directory/offices/{office_id}"): ("office", None),

    ("GET", "/offices/{office_id}/history"): ("office", None),

    ("GET", "/notes/{office_id}"): ("office", None),
    ("POST", "/notes/{office_id}"): ("office", {"text": "probe"}),
    ("PATCH", "/notes/item/{note_id}"): ("note", {"text": "probe"}),
    ("DELETE", "/notes/item/{note_id}"): ("note", None),

    ("POST", "/notifications/{notification_id}/dismiss"): ("notification", None),


    ("GET", "/offices/{office_id}"): ("office", None),
    ("PATCH", "/offices/{office_id}"): ("office", {}),
    ("POST", "/offices/{office_id}/verify"): ("office", None),
    # A steward's cancel of a closing day; the side's own office with one.
    ("DELETE", "/offices/{office_id}/scheduled-closure"): ("scheduled_office", None),

    ("PATCH", "/saved-filters/{saved_filter_id}"): ("saved_filter", {}),
    ("DELETE", "/saved-filters/{saved_filter_id}"): ("saved_filter", None),

    ("GET", "/snapshots/{snapshot_id}"): ("snapshot", None),
    ("POST", "/snapshots/{snapshot_id}/restore"): ("snapshot", None),

    ("GET", "/tickets/{ticket_id}"): ("shared_ticket", None),
    ("POST", "/tickets/{ticket_id}/messages"): ("shared_ticket", {"body": "probe"}),
    # The one-POST-per-action ticket routes. Each
    # is probed by a Master, who reads every ticket of their own clinic; a
    # body id (assign, move) names nothing real, so the caller's own row
    # answers 400/403/409 and never 404.
    ("POST", "/tickets/{ticket_id}/take"): ("shared_ticket", None),
    ("POST", "/tickets/{ticket_id}/release"): ("shared_ticket", None),
    ("POST", "/tickets/{ticket_id}/assign"): ("shared_ticket", {"user_id": "probe"}),
    ("POST", "/tickets/{ticket_id}/move"): ("shared_ticket", {"team_id": "probe"}),
    ("POST", "/tickets/{ticket_id}/send-to-triage"): ("shared_ticket", {"reason": "needs_master_decision"}),
    ("POST", "/tickets/{ticket_id}/resolve"): ("shared_ticket", {"reply": "probe"}),
    ("POST", "/tickets/{ticket_id}/withdraw"): ("shared_ticket", None),
    ("POST", "/tickets/{ticket_id}/category"): ("shared_ticket", {"category": "question"}),
    ("POST", "/tickets/{ticket_id}/seen"): ("shared_ticket", None),
    # The two clinic vendor routes: no body;
    # the ticket is looked up with org_id = the caller's. The caller's own
    # withdraw, with nothing sent, answers 409, never 404.

    # The team object routes: the marked team the `tenant_pair`
    # override above adds per side. Archiving the caller's own answers 409
    # (it is its Basic account's only team), never 404.
    ("GET", "/teams/{team_id}/members"): ("team", None),
    ("GET", "/teams/{team_id}/ceiling-preview"): ("team", None),
    ("PATCH", "/teams/{team_id}"): ("team", {}),
    ("POST", "/teams/{team_id}/archive"): ("team", {}),


    ("PATCH", "/users/{user_id}"): ("user_staff", {}),
    ("DELETE", "/users/{user_id}"): ("user_staff", None),
    ("POST", "/users/{user_id}/mfa/reset"): ("user_staff", None),
    ("POST", "/users/{user_id}/reset-password"): ("user_staff", {}),
    ("POST", "/users/{user_id}/sign-out-everywhere"): ("user_staff", None),
}

# (method, path) -> query parameters, or a callable given the *other* tenant's
# bundle when the sharpest probe is that tenant's own value.
LIST_ROUTES = {
    # The map's switch and counts in Master settings (org_id = the caller's): counts, and the names of the
    # caller's own offices that could not be placed. See MAY_ANSWER_UNMARKED.
    ("GET", "/map/places"): {},

    ("GET", "/catalog/custom-columns"): {},
    ("GET", "/catalog/insurance-plans"): {},
    # The global insurer x line reference (no org_id); nothing of either tenant is in it.
    ("GET", "/catalog/insurers"): {},
    ("GET", "/catalog/locations"): {},
    # The typed location options of the caller's org.
    ("GET", "/catalog/places"): {},
    # The caller's org's areas.
    ("GET", "/catalog/areas"): {},

    # The two directory list routes. With no filters, /search
    # returns every open office in the org (app/directory_search.py
    # _matched_offices with specialty="" and name=""), which surfaces the
    # seeded "office" row's marked provider_name -- no directory-specific
    # fixture row needed here. /layer-matches answers `[]` with no specialty
    # (see MAY_ANSWER_UNMARKED below); its specialty-scoped case is in
    # test_directory_search.py, not this generic tenant walk.
    ("GET", "/directory/search"): {},
    ("GET", "/directory/layer-matches"): {},
    # The empty directory's filter counts. Counts only, but
    # keyed by the caller's own marked plan, town and county names, so the
    # caller's marker shows; the other tenant's plans and places never do.
    ("GET", "/directory/filter-counts"): {},

    # "all" rather than the default "Pending", so the decided request is in
    # scope too -- a leak in the decided branch would otherwise go unread.
    ("GET", "/change-requests"): {"status": "all"},
    ("GET", "/change-requests/mine"): {},

    ("GET", "/history"): {},

    ("GET", "/logs"): {},
    ("GET", "/logs/event-types"): {},
    # A POST: it writes its own audit row, so it is not a GET.
    ("POST", "/logs/export"): {},
    # The whole directory as a spreadsheet; a POST for the same reason.
    ("POST", "/list-export"): {},

    ("GET", "/notes"): {},
    ("GET", "/notifications"): {},

    # Master's PHI review. The one route that reads other people's private
    # notes, which makes it the one where a tenant leak would cost the most --
    # the fixture seeds text that trips the heuristic in both tenants so this
    # returns rows rather than an empty page.
    ("GET", "/phi-review"): {},

    ("GET", "/offices"): {"include_closed": "true"},
    ("GET", "/offices/closed"): {},
    # The grouped view of the same rows. Probed unfiltered, like /offices: a
    # group folds several offices into one row and carries them inline, so a
    # leak here would surface as a foreign site nested inside a row that looks
    # native from the outside. Scanning the whole body is what catches that.
    ("GET", "/offices/groups"): {"include_closed": "true"},
    # Search for the other tenant's office by name. The generic scan would pass
    # on an empty result for any reason; this one asks the question directly.
    ("GET", "/offices/similar"): lambda foreign: {"name": foreign["office"].provider_name},

    ("GET", "/quality-report"): {},
    ("GET", "/quality/worklists"): {},
    ("GET", "/saved-filters"): {},
    ("GET", "/snapshots"): {},
    ("GET", "/specialties"): {},
    ("GET", "/subspecialties"): {},
    # "all" rather than the default For me: a Master's For me holds only New
    # tickets in queues, and the seeded tickets predate the teams migration.
    ("GET", "/tickets"): {"view": "all"},
    ("GET", "/tickets/summary"): {},
    ("GET", "/teams"): {},
    ("GET", "/ticket-routes"): {},
    ("GET", "/users"): {},
    # The Master's tour states, one row per person of the
    # caller's clinic (clinic_people), each carrying their marked display name.
    ("GET", "/training/tours"): {},
}

# List routes that answer with no marked row of the caller's own, and why.
#
# Every other list route has to show the caller their own marker, because a
# route that answers an empty page passes the leak scan without having proved
# anything -- the same trap the object walk's own-row check exists to close.
# Fail-closed: a new list route is required to return marked rows unless
# somebody puts it here on purpose.
MAY_ANSWER_UNMARKED = {
    ("GET", "/map/places"):
        "Counts, and the names of offices that could not be placed. No office of this walk has been looked up "
        "(the switch is off for both tenants), so no name is listed. tests/test_map_places.py::"
        "test_the_switch_reaches_only_the_masters_own_clinic lists a placed-out office of each clinic.",
    ("GET", "/catalog/insurers"):
        "The global insurer x line options (insurance_nodes has no org_id and holds no "
        "clinic's row), so neither tenant has a marked row in it. Only the order reads the caller's own office "
        "states (org_id = the caller's); the leak scan above still checks the answer.",
    ("GET", "/catalog/places"):
        "Reference labels (Census towns, counties, places) and the caller's own areas; the tenant fixture files "
        "no town, so it lists nothing marked. Every read is scoped by org_id (app/geo_filter.py place_options), "
        "which the leak scan above still checks; tests/test_catalog_places.py::test_another_orgs_places_never_show "
        "covers another clinic.",
    ("GET", "/tickets/summary"):
        "Counts and ids only: a Master who is on no "
        "team has no queue tab, so no team name is in it either. Every count is "
        "scoped by org_id, which the leak scan above still checks.",
    ("GET", "/directory/layer-matches"):
        "Answers `[]` with no specialty filter (app/directory_search.py "
        "build_layer_matches: '`[]` with no specialty'), so there is no row "
        "of the caller's own for this walk to show at the default query. "
        "The specialty-scoped case is A1's own test_directory_search.py, not "
        "this generic tenant walk. The scan above -- that the other tenant's "
        "marker never appears -- still runs and still holds against an "
        "always-empty page.",
}

# Routes whose path parameter is a vocabulary term -- a specialty name -- and
# not an object id. There is no row to hide, so 404 is the wrong answer and
# these cannot join the walk above. What must hold instead is that acting on a
# term another tenant happens to use changes nothing of theirs, which
# `test_a_vocabulary_term_reaches_no_other_tenants_rows` checks for all four.
VALUE_ROUTES = {
    ("GET", "/specialties/{value}/affected"),
    ("DELETE", "/specialties/{value}"),
    ("GET", "/subspecialties/{value}/affected"),
    ("DELETE", "/subspecialties/{value}"),
}

# Routes with no tenant-scoped identifier to pass, and why each is one.
#
# Two kinds live here. The first is routes that read or write nothing but the
# caller's own account. The second is creates: they take no id in the path, and
# the org_id they write comes from the caller's account row rather than from the
# request, so there is nothing for a caller to point at another tenant. Where a
# create *does* accept an object id in its body, the entry names the test that
# covers it -- a body reference is not something this walk can see.
ALLOW_LISTED = {
    ("PUT", "/map/switch"):
        "A Master turns their own clinic's map and address lookups on or off (org_id from the account row, never "
        "the request). Accepts no identifier. tests/test_map_places.py::"
        "test_the_switch_reaches_only_the_masters_own_clinic covers another clinic.",
    ("GET", "/list-import"):
        "A Master's own clinic: its open office count, its towns' states and whether the town list is loaded "
        "(org_id = the caller's). Accepts no identifier.",
    ("POST", "/list-import/preview"):
        "A Master's own spreadsheet against the caller's own directory (org_id from the account row, never the "
        "request); writes nothing. A plan named in the body is looked up in the caller's organization only. "
        "tests/test_list_load.py::test_a_load_reaches_only_the_masters_own_organization covers another clinic.",
    ("POST", "/list-import/apply"):
        "A create: offices added to the caller's own directory (org_id from the account row). A plan named in the "
        "body is looked up in the caller's organization only. "
        "tests/test_list_load.py::test_a_load_reaches_only_the_masters_own_organization covers another clinic.",
    ("GET", "/offices/{office_id}/place"):
        "One office's map place (app/routers/map_places.py `_office`): the office is looked up in the caller's own "
        "organization (org_id = the caller's) and shown to it, and every one answers 404 while the organization's "
        "map switch is off, as it is for both tenants here. "
        "tests/test_map_places_person.py::test_another_clinics_office_cannot_be_placed covers another clinic with "
        "both maps on.",
    ("PUT", "/offices/{office_id}/place"):
        "One office's map place (app/routers/map_places.py `_office`): the office is looked up in the caller's own "
        "organization (org_id = the caller's) and shown to it, and every one answers 404 while the organization's "
        "map switch is off, as it is for both tenants here. "
        "tests/test_map_places_person.py::test_another_clinics_office_cannot_be_placed covers another clinic with "
        "both maps on.",
    ("DELETE", "/offices/{office_id}/place"):
        "One office's map place (app/routers/map_places.py `_office`): the office is looked up in the caller's own "
        "organization (org_id = the caller's) and shown to it, and every one answers 404 while the organization's "
        "map switch is off, as it is for both tenants here. "
        "tests/test_map_places_person.py::test_another_clinics_office_cannot_be_placed covers another clinic with "
        "both maps on.",
    ("POST", "/offices/{office_id}/place/undo"):
        "One office's map place (app/routers/map_places.py `_office`): the office is looked up in the caller's own "
        "organization (org_id = the caller's) and shown to it, and every one answers 404 while the organization's "
        "map switch is off, as it is for both tenants here. "
        "tests/test_map_places_person.py::test_another_clinics_office_cannot_be_placed covers another clinic with "
        "both maps on.",
    ("POST", "/offices/{office_id}/place/keep"):
        "One office's map place (app/routers/map_places.py `_office`): the office is looked up in the caller's own "
        "organization (org_id = the caller's) and shown to it, and every one answers 404 while the organization's "
        "map switch is off, as it is for both tenants here. "
        "tests/test_map_places_person.py::test_another_clinics_office_cannot_be_placed covers another clinic with "
        "both maps on.",
    ("GET", "/offices/home"):
        "Where the search map opens: the box of the caller's own placed offices, from GET /offices' own query "
        "(org_id = the caller's, app/routers/offices.py _directory_query), answered as one box of numbers, and 404 "
        "while the organization's map switch is off, as it is for both tenants here. Accepts no identifier. "
        "tests/test_map_home.py::test_each_clinic_opens_on_its_own_offices covers another clinic.",
    ("GET", "/offices/points"):
        "The map's pins: GET /offices' own query (org_id = the caller's, app/routers/offices.py "
        "_directory_query) answered as integer ids and points only, so this walk's marker and uuid scan "
        "has nothing to find, and 404 while the organization's map switch is off, as it is for both tenants "
        "here. Accepts no identifier. tests/test_map_points.py::test_two_orgs_each_see_only_their_own_pins "
        "and ::test_a_box_never_reaches_another_orgs_pin cover another clinic.",
    ("GET", "/health"):
        "Liveness probe. Returns {'status': 'ok'}; reads no table and takes no token.",
    ("POST", "/sign-in-address"):
        "Pre-auth sign-in resolution; no caller, so no tenant to scope by. Reads "
        "one account's auth_email by exact contact-email match and answers one "
        "fixed shape (null when there is no mapping, never the input) -- "
        "test_sign_in_address.py covers both tenants' addresses resolving by the "
        "same rule.",
    ("POST", "/auth/forgot-password"):
        "Self-service password reset; no caller, so no tenant to scope by. Looks "
        "one account up by exact username or contact email, answers the same 202 "
        "whatever it finds, and mails a recovery link only to that account's own "
        "contact email. tests/test_forgot_password.py covers it.",
    ("POST", "/auth/oidc/link"):
        "Using a setup link (AUTH_PROVIDER=oidc only). The caller has no account here yet, so no tenant to "
        "scope by; the link itself names the one account it may link, in the link's own organization, and "
        "only when the signed-in address equals that account's. tests/test_oidc_accounts.py covers it.",
    ("GET", "/me"):
        "The caller's own account row. Accepts no identifier, so there is nothing to scope.",
    ("PATCH", "/me"):
        "Writes the caller's own row. MeUpdate has no org_id, role or username field.",
    ("POST", "/me/password-changed"):
        "Writes the caller's own row only (the session cut-off and the kept session). "
        "No body and no identifier; the account comes from the token.",
    ("POST", "/me/sign-out"):
        "Ends the caller's own user_sessions row only (the token's session_id, matched with the caller's user "
        "id). No body and no identifier; the account comes from the token.",
    ("POST", "/me/sign-out-everywhere"):
        "Writes the caller's own row (the session cut-off) and ends the caller's own user_sessions rows only "
        "(matched on the caller's user id). No body and no identifier; the account comes from the token.",

    ("POST", "/catalog/custom-columns"):
        "Creates a custom column in the caller's org. Body is a name.",
    ("POST", "/catalog/insurance-plans"):
        "Adds an insurance plan to the caller's org. Body is a reference id (a global insurance_nodes line) or, "
        "for the old tab, a name.",
    ("POST", "/catalog/areas"):
        "Creates an area in the caller's org. Body is a name and typed town ids ('town:<geoid>', the global "
        "reference); each town row is found or made in the caller's org by geoid, never read by id.",

    ("POST", "/change-requests"):
        "Creates a request in the caller's org. Its body does carry office ids -- "
        "test_submitting_against_another_tenants_office_is_404 covers the single-office "
        "form and the closure successor; test_change_requests.py covers the bulk form.",

    ("POST", "/offices"):
        "Creates an office in the caller's org. OfficeCreate names plans and columns "
        "by name, and each name is resolved within the caller's org or refused (400).",

    ("POST", "/saved-filters"):
        "Creates a saved filter owned by the caller. saved_filters is keyed to the "
        "account, not the org; the body is a name and a filter blob.",

    ("POST", "/specialties"):
        "Creates a specialty in the caller's org. Body is a name.",
    ("PATCH", "/specialties/rename"):
        "Renames a specialty across the caller's org by value. Body is two names.",
    ("POST", "/specialties/merge"):
        "Merges specialty values within the caller's org. Body is names.",
    ("POST", "/subspecialties"):
        "Creates a subspecialty in the caller's org. Its body may name a parent "
        "specialty_id -- test_naming_another_tenants_specialty_id_is_404 covers that.",
    ("PATCH", "/subspecialties/rename"):
        "Renames a subspecialty across the caller's org by value. Body is two names.",
    ("POST", "/subspecialties/merge"):
        "Merges subspecialty values within the caller's org. Body is names.",

    ("POST", "/tickets"):
        "Files a ticket in the caller's org. org_id is copied from the caller's row; "
        "test_tickets.py proves an org_id sent in the body is ignored.",

    ("POST", "/requests/addition"):
        "Files a ticket in the caller's org and sends it to Master triage; org_id is "
        "copied from the caller's row, and the body (kind, text, lines, or standard names) names no row "
        "of any tenant.",
    ("POST", "/users"):
        "Creates an account in the caller's org. UserCreate has no org_id field. Its "
        "team_ids are looked up with org_id = the caller's -- "
        "test_teams.py::test_other_clinics_team_ids_are_the_identical_400.",

    # Teams and ticket routes.
    ("POST", "/teams"):
        "Creates a team in the caller's org; org_id comes from the caller's row. "
        "test_teams.py::test_create_and_rename_audit_ids_only proves an org_id and a "
        "kind sent in the body are ignored.",
    ("PUT", "/ticket-routes"):
        "Takes no path id; each team id in the body is looked up with org_id = the "
        "caller's, and another clinic's answers the identical 400 -- "
        "test_teams.py::test_other_clinics_team_ids_are_the_identical_400.",
    ("PUT", "/teams/{team_id}/members/{user_id}"):
        "Two object ids in the path, which the one-parameter walk cannot fill. Both "
        "are looked up with org_id = the caller's: "
        "test_teams.py::test_team_path_ids_of_another_clinic_are_404.",
    ("DELETE", "/teams/{team_id}/members/{user_id}"):
        "Two object ids in the path, as PUT above: "
        "test_teams.py::test_team_path_ids_of_another_clinic_are_404.",
    ("POST", "/notifications/dismiss-many"):
        "The caller's own rows only: the ids are filtered by user_id = the caller, "
        "and anyone else's is ignored -- "
        "test_ticket_notifications.py::test_dismiss_many_and_seen_touch_only_the_callers_rows.",

    ("GET", "/vocabulary/library"):
        "Answers the shared standard list (the vocabulary file, the same for every clinic) with an on_list flag read "
        "from the caller's own clinic rows only; no other clinic's rows are read.",
    ("POST", "/vocabulary/library/add"):
        "writes only the caller's own clinic rows; keys come from the shared vocabulary file "
        "(app/vocabulary.json).",
    ("GET", "/vocabulary/suggest"):
        "Answers from the shared vocabulary file only (app/vocabulary.json): "
        "no table, no org, no id; the file holds no clinic marks (IMT and THAT are not in it). "
        "Org-free by design.",
    ("GET", "/vocabulary/standard"):
        "Answers from the shared vocabulary file, the shared insurance list (insurance_nodes, no org_id) and the "
        "shared geography reference only: no clinic table, no org, no id. Org-free by design.",

}


# ─── Walking the live route table ────────────────────────────────────────────

def _live_routes() -> set[tuple[str, str]]:
    """Every (method, path) the application serves, framework routes excluded."""
    found = set()
    for route in _endpoint_routes(app.routes):
        if route.endpoint.__module__.rsplit(".", 1)[-1] in _FRAMEWORK_MODULES:
            continue
        for method in route.methods:
            if method not in ("HEAD", "OPTIONS"):
                found.add((method, route.path))
    return found


def _needles(bundle) -> list[str]:
    """What proves a row of this tenant's crossed into a response.

    The marker catches a value that travelled; the uuid keys catch a row that
    travelled without any of its text -- an id in a list, a foreign key echoed
    back. Integer keys are deliberately left out: office id 3 exists in both
    tenants, so scanning for it would report a leak on every response.
    """
    return [
        bundle["marker"],
        bundle["org"].id,
        *[u.id for u in bundle["users"].values()],
        bundle["pending_request"].id,
        bundle["decided_request"].id,
        bundle["shared_ticket"].id,
        bundle["master_ticket"].id,
        bundle["team"].id,
        bundle["snapshot"].id,
    ]


def _fill(path: str, value) -> str:
    params = _PATH_PARAM.findall(path)
    assert len(params) == 1, f"{path} has {len(params)} path parameters; the walk fills one"
    return path.replace("{" + params[0] + "}", str(value))


def _call(client, method, path, headers, body=None, params=None):
    return client.request(method, path, headers=headers, json=body, params=params or {})


def _directions(tenant_pair):
    """Both ways round, as (label, caller's tenant, caller's headers, other tenant).

    A boundary that only holds in one direction is luck. Checking both is also
    what makes the fixture's parallel seeding worth having.
    """
    return [
        ("a->b", tenant_pair["a"], OWNER_A, tenant_pair["b"]),
        ("b->a", tenant_pair["b"], OWNER_B, tenant_pair["a"]),
    ]


# ─── The audit itself ────────────────────────────────────────────────────────

def test_every_route_declares_its_tenant_story():
    """A route in none of the four tables fails the build.

    This is the assertion that keeps the rest of this module honest. Without it
    the walk covers whatever it happened to cover on the day it was written, and
    a route added next month is silently exempt.
    """
    tables = {
        "OBJECT_ROUTES": set(OBJECT_ROUTES),
        "LIST_ROUTES": set(LIST_ROUTES),
        "VALUE_ROUTES": set(VALUE_ROUTES),
        "ALLOW_LISTED": set(ALLOW_LISTED),
    }
    declared = set().union(*tables.values())
    live = _live_routes()

    undeclared = sorted(live - declared)
    assert not undeclared, (
        "These routes exist but no table says how tenancy applies to them:\n"
        + "\n".join(f"  {m} {p}" for m, p in undeclared)
        + "\n\nAdd each to OBJECT_ROUTES, LIST_ROUTES or VALUE_ROUTES in "
          "tests/test_tenant_isolation.py, or to ALLOW_LISTED with a reason."
    )

    stale = sorted(declared - live)
    assert not stale, (
        "These routes are declared but no longer served:\n"
        + "\n".join(f"  {m} {p}" for m, p in stale)
    )

    for name, entries in tables.items():
        for other_name, other in tables.items():
            if name < other_name:
                overlap = sorted(entries & other)
                assert not overlap, f"{name} and {other_name} both claim {overlap}"

    # Guards against an entry recorded without a reason, in either exemption list.
    for table in (ALLOW_LISTED, MAY_ANSWER_UNMARKED):
        for route, why in table.items():
            assert why.strip(), f"{route} is exempted with no reason given"

    unknown = sorted(set(MAY_ANSWER_UNMARKED) - set(LIST_ROUTES))
    assert not unknown, f"MAY_ANSWER_UNMARKED names routes that are not list routes: {unknown}"


@pytest.mark.parametrize(
    "method,path", sorted(OBJECT_ROUTES), ids=lambda v: v if isinstance(v, str) else str(v))
def test_object_route_refuses_the_other_tenants_id(client, tenant_pair, method, path):
    """The other tenant's id must answer 404. Never 403, never 200, never 500.

    404 rather than 403 because 403 confirms the row exists, which tells an
    enumerating caller which ids are real in a tenant they cannot read. 500
    would mean the row was found and something downstream refused it, which is
    the boundary failing late instead of early.
    """
    bundle_key, body = OBJECT_ROUTES[(method, path)]
    for label, _mine, my_headers, theirs in _directions(tenant_pair):
        target = _fill(path, theirs[bundle_key].id)
        resp = _call(client, method, target, my_headers, body)
        assert resp.status_code == 404, (
            f"{label}: {method} {target} answered {resp.status_code}, expected 404. "
            f"Body: {resp.text[:400]}"
        )


@pytest.mark.parametrize(
    "method,path", sorted(OBJECT_ROUTES), ids=lambda v: v if isinstance(v, str) else str(v))
def test_object_route_still_finds_its_own_tenants_id(client, tenant_pair, method, path):
    """The same probe, against the caller's own row, must not 404.

    Without this the test above passes for the wrong reason: a probe that hits
    nothing -- a body the route rejects, a role that cannot reach it, an id of
    the wrong type -- answers 404 too, and would read as a boundary holding.

    `!= 404` rather than `== 200` on purpose. Some of these routes have other
    honest refusals for a row they *did* find (a reset for an account with no
    linked identity is a 400), and turning those into expectations here would
    make this file a second copy of every route's business rules.
    """
    bundle_key, body = OBJECT_ROUTES[(method, path)]
    for label, mine, my_headers, _theirs in _directions(tenant_pair):
        target = _fill(path, mine[bundle_key].id)
        resp = _call(client, method, target, my_headers, body)
        assert resp.status_code != 404, (
            f"{label}: {method} {target} could not find this tenant's own row. "
            f"The cross-tenant check for this route proves nothing until this passes. "
            f"Body: {resp.text[:400]}"
        )


@pytest.mark.parametrize(
    "method,path", sorted(LIST_ROUTES), ids=lambda v: v if isinstance(v, str) else str(v))
def test_list_route_returns_no_other_tenants_rows(client, tenant_pair, method, path):
    """Scan the whole response body, not the parsed rows.

    A leak that reaches a nested field, a summary count's label, a CSV cell or
    an id echoed inside a JSON blob is still a leak, and a check that walked
    only the top-level rows of each response would miss every one of them.
    """
    spec = LIST_ROUTES[(method, path)]
    for label, mine, my_headers, theirs in _directions(tenant_pair):
        params = spec(theirs) if callable(spec) else spec
        resp = _call(client, method, path, my_headers, params=params)
        assert resp.status_code == 200, f"{label}: {method} {path} -> {resp.status_code} {resp.text[:300]}"

        haystack = resp.text.lower()
        for needle in _needles(theirs):
            assert needle.lower() not in haystack, (
                f"{label}: {method} {path} leaked {needle!r} from the other tenant.\n"
                f"Body: {resp.text[:600]}"
            )

        # The scan above passes on an empty page, so the route has to be shown
        # answering with something first. See MAY_ANSWER_UNMARKED.
        if (method, path) not in MAY_ANSWER_UNMARKED:
            assert mine["marker"].lower() in haystack, (
                f"{label}: {method} {path} showed the caller none of their own marked rows, "
                f"so finding none of the other tenant's proves nothing. Seed a row this route "
                f"returns in tests/conftest.py, or add the route to MAY_ANSWER_UNMARKED."
            )


def test_a_vocabulary_term_reaches_no_other_tenants_rows(client, tenant_pair, db_session):
    """The `{value}` routes take a term, so the answer is scope, not 404.

    One tenant reads and then deletes a specialty by a name only the other
    tenant uses. The honest answer is "that changed nothing", and the other
    tenant's office and catalog rows must be exactly as they were -- including
    after the destructive verbs, which is the case worth proving.
    """
    for label, _mine, my_headers, theirs in _directions(tenant_pair):
        specialty_value = f"{theirs['marker']} Cardiology"
        subspecialty_value = f"{theirs['marker']} Echo"
        office_id, specialty_id, subspecialty_id = (
            theirs["office"].id, theirs["specialty"].id, theirs["subspecialty"].id)

        for method, path in [("GET", f"/specialties/{specialty_value}/affected"),
                             ("GET", f"/subspecialties/{subspecialty_value}/affected")]:
            resp = _call(client, method, path, my_headers)
            assert resp.status_code == 200, f"{label}: {method} {path} -> {resp.status_code}"
            assert resp.json()["count"] == 0, f"{label}: {path} counted another tenant's offices"
            assert theirs["marker"].lower() not in resp.text.lower()

        # A term this tenant's catalog and offices do not carry is a 404
        # answered before anything changes. Same scope answer: nothing of
        # theirs is found, named or rewritten.
        for method, path in [("DELETE", f"/specialties/{specialty_value}"),
                             ("DELETE", f"/subspecialties/{subspecialty_value}")]:
            resp = _call(client, method, path, my_headers)
            assert resp.status_code == 404, f"{label}: {method} {path} -> {resp.status_code}"
            assert theirs["marker"].lower() not in resp.text.lower()

        db_session.expire_all()
        office = db_session.get(Office, office_id)
        assert office.specialty == specialty_value, label
        assert office.subspecialty == subspecialty_value, label
        assert db_session.get(Specialty, specialty_id) is not None, label
        assert db_session.get(Subspecialty, subspecialty_id) is not None, label


# ─── Object ids carried in a body or a query string ──────────────────────────
#
# The walk above only sees ids in a path. These three are the places an id
# reaches the server another way, so each is checked by hand.

def test_submitting_against_another_tenants_office_is_404(client, tenant_pair):
    """A change request naming an office the caller cannot see is refused."""
    theirs = tenant_pair["b"]["office"].id
    mine = tenant_pair["a"]["office"].id

    resp = client.post("/change-requests", json={
        "change_type": "update", "office_id": theirs, "payload": {"phone": "262-555-0108"},
    }, headers=OWNER_A)
    assert resp.status_code == 404, resp.text

    # A closure request's successor is checked at submission too, not only
    # at approval, so another tenant's id
    # is never stored on a Pending row. Same 400 the approval gives.
    submitted = client.post("/change-requests", json={
        "change_type": "close_office", "office_id": mine,
        "payload": {"reason": "merged", "successor_office_id": theirs},
    }, headers=OWNER_A)
    assert submitted.status_code == 400, submitted.text
    assert "successor" in submitted.json()["detail"].lower()


# ─── every office id a change request carries in its body ────────────────────
#
# The test above covers `update` only. A body `office_id` stored unchecked on
# `add_office`, `add_offices` or `bulk_update` would leak the other clinic's
# office name and website through the check job, and answer 500 (FK) for an id
# that does not exist -- an existence oracle. Every change type is walked here,
# with the other tenant's id and with an id nobody holds; both must get the
# same 404, and nothing may be written.

_NO_SUCH_OFFICE = 987654


def _change_body(change_type: str, office_id: int, own: dict) -> dict:
    """A body that would be accepted for `change_type` with the caller's own office."""
    if change_type == "update":
        return {"change_type": "update", "office_id": office_id, "payload": {"phone": "262-555-0111"}}
    if change_type == "add_office":
        return {"change_type": "add_office", "office_id": office_id,
                "payload": {"provider_name": "Probe Office", "phone": "262-555-0111"}}
    if change_type == "add_offices":
        return {"change_type": "add_offices", "office_id": office_id,
                "payload": {"provider_name": "Probe Practice",
                            "locations": [{"location": "Probeville", "region": "Probe County"}]}}
    if change_type == "bulk_update":
        # `office_id` beside a valid, own `office_ids` list: the list was checked, the single id was not.
        return {"change_type": "bulk_update", "office_id": office_id, "office_ids": [own["office"].id],
                "payload": {"phone": "262-555-0111"}}
    if change_type == "bulk_update_list":
        return {"change_type": "bulk_update", "office_ids": [own["office"].id, office_id],
                "payload": {"phone": "262-555-0111"}}
    if change_type == "close_office":
        return {"change_type": "close_office", "office_id": office_id, "payload": {"reason": "Probe"}}
    if change_type == "reopen_office":
        return {"change_type": "reopen_office", "office_id": office_id, "payload": {"reason": "Probe"}}
    raise AssertionError(change_type)


# Which of the caller's own rows each change type is valid against (positive control).
_OWN_TARGET = {
    "update": "office", "add_office": "office", "add_offices": "office", "bulk_update": "office",
    "bulk_update_list": "office", "close_office": "office", "reopen_office": "closed_office",
}


def _request_count(db_session, org_id: str) -> int:
    from app.models import ChangeRequest
    db_session.expire_all()
    return db_session.query(ChangeRequest).filter(ChangeRequest.org_id == org_id).count()


@pytest.mark.parametrize("change_type", sorted(_OWN_TARGET))
def test_a_change_request_naming_another_tenants_office_in_its_body_is_404(
        client, tenant_pair, db_session, change_type):
    a, b = tenant_pair["a"], tenant_pair["b"]
    theirs = b[_OWN_TARGET[change_type]].id
    before = _request_count(db_session, a["org"].id)

    foreign = client.post("/change-requests", json=_change_body(change_type, theirs, a), headers=OWNER_A)
    missing = client.post("/change-requests", json=_change_body(change_type, _NO_SUCH_OFFICE, a), headers=OWNER_A)

    assert foreign.status_code == 404, foreign.text
    # No existence oracle: an id nobody holds answers exactly like another clinic's id (never a 500 from the FK).
    assert missing.status_code == 404, missing.text
    assert foreign.json() == missing.json()
    assert MARKER_B.lower() not in foreign.text.lower()
    # Refused before anything is written.
    assert _request_count(db_session, a["org"].id) == before


@pytest.mark.parametrize("change_type", sorted(_OWN_TARGET))
def test_a_change_request_naming_its_own_office_in_its_body_still_files(
        client, tenant_pair, db_session, change_type):
    """The positive control: the check above refuses by tenant, not by shape."""
    a = tenant_pair["a"]
    own_id = a[_OWN_TARGET[change_type]].id
    body = _change_body(change_type, own_id, a)
    if change_type == "bulk_update_list":
        body["office_ids"] = [own_id]
    resp = client.post("/change-requests", json=body, headers=OWNER_A)
    assert resp.status_code == 201, resp.text


def test_a_change_request_naming_another_tenants_office_is_refused(client, tenant_pair, db_session):
    """The leak path: a request naming another clinic's office is refused before anything is filed."""
    a, b = tenant_pair["a"], tenant_pair["b"]
    resp = client.post("/change-requests", json=_change_body("add_office", b["office"].id, a), headers=OWNER_A)
    assert resp.status_code == 404, resp.text



@pytest.mark.parametrize("successor", ["theirs", "missing"])
def test_a_closure_naming_another_tenants_successor_is_refused_at_submission(
        client, tenant_pair, db_session, successor):
    a, b = tenant_pair["a"], tenant_pair["b"]
    sid = b["office"].id if successor == "theirs" else _NO_SUCH_OFFICE
    before = _request_count(db_session, a["org"].id)
    resp = client.post("/change-requests", json={
        "change_type": "close_office", "office_id": a["office"].id,
        "payload": {"reason": "merged", "successor_office_id": sid},
    }, headers=OWNER_A)
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "The office named as successor was not found"
    assert _request_count(db_session, a["org"].id) == before


def test_a_closure_naming_its_own_successor_still_files(client, tenant_pair):
    a = tenant_pair["a"]
    resp = client.post("/change-requests", json={
        "change_type": "close_office", "office_id": a["office"].id,
        "payload": {"reason": "merged", "successor_office_id": a["scheduled_office"].id},
    }, headers=OWNER_A)
    assert resp.status_code == 201, resp.text


def test_a_lifecycle_request_takes_no_lock_on_another_tenants_office(client, tenant_pair, monkeypatch):
    """`lock_rows` runs after the org check, so a caller can never briefly lock another clinic's office row:
    the lock is taken only on an office the caller owns."""
    from app.routers import change_requests as cr_module
    locked: list = []
    monkeypatch.setattr(cr_module, "lock_rows", lambda db, model, ids: locked.extend(ids))
    a, b = tenant_pair["a"], tenant_pair["b"]
    resp = client.post("/change-requests", json=_change_body("close_office", b["office"].id, a), headers=OWNER_A)
    assert resp.status_code == 404, resp.text
    assert b["office"].id not in locked


def test_naming_another_tenants_specialty_id_is_404(client, tenant_pair):
    """A subspecialty cannot be parented to a specialty in another tenant."""
    resp = client.post("/subspecialties", json={
        "value": "Probe", "specialty_id": tenant_pair["b"]["specialty"].id,
    }, headers=OWNER_A)
    assert resp.status_code == 404, resp.text


def test_filtering_by_another_tenants_user_id_returns_nothing(client, tenant_pair):
    """A route takes a user id as a query filter rather than as a lookup.

    It cannot answer 404 -- an empty list is the correct answer to a filter
    that matches nothing -- so what has to hold is that the filter is applied
    inside the caller's organization and never widens it.
    """
    stranger = tenant_pair["b"]["users"]["staff"].id

    logs = client.get("/logs", params={"user_id": stranger, "days": 3650}, headers=OWNER_A)
    assert logs.status_code == 200
    assert logs.json()["total"] == 0
    assert MARKER_B.lower() not in logs.text.lower()


# ─── The fixture's own guarantees ────────────────────────────────────────────

def test_the_two_tenants_are_actually_parallel(tenant_pair):
    """If the seeding drifts, every check above passes for the wrong reason.

    A missing row means the id substituted into a path belongs to nothing, and a
    404 that proves the row does not exist reads exactly like a 404 that proves
    the boundary holds.
    """
    a, b = tenant_pair["a"], tenant_pair["b"]
    assert a["org"].id != b["org"].id

    rows = sorted(set(a) - {"org", "users", "marker"})
    assert set(rows) == set(b) - {"org", "users", "marker"}, "the two bundles hold different rows"
    # Every key OBJECT_ROUTES substitutes has to be one of these.
    assert {key for key, _ in OBJECT_ROUTES.values()} <= set(rows)

    for key in rows:
        assert a[key].id is not None, f"tenant A has no {key}"
        assert b[key].id is not None, f"tenant B has no {key}"
        assert a[key].id != b[key].id, f"{key} shares a key between tenants"

    for side in (a, b):
        roles = {u.role.value for u in side["users"].values()}
        assert roles == {"lite", "staff", "steward", "owner"}


def test_the_markers_cannot_match_each_others_data(tenant_pair):
    """The scan is a substring search, so the two markers must not overlap."""
    assert MARKER_A not in MARKER_B and MARKER_B not in MARKER_A
    for label, mine, _headers, theirs in _directions(tenant_pair):
        for needle in _needles(theirs):
            assert needle not in _needles(mine), f"{label}: {needle!r} is shared"


# ─── links, aliases, crosswalk ───────────────────────────────────────────────

_LINK_AND_ALIAS_READS = (
    ("/directory/search", "specialty", "linked_specialty"),
    ("/offices", "specialty", "linked_specialty"),
    ("/offices/groups", "specialty", "linked_specialty"),
    ("/directory/search", "name", "office_alias"),
    ("/offices", "name", "office_alias"),
)


def _term(bundle, key):
    row = bundle[key]
    return row.name if key == "linked_specialty" else row.alias


@pytest.mark.parametrize("path,param,key", _LINK_AND_ALIAS_READS)
def test_another_tenants_link_or_alias_finds_nothing_and_ones_own_still_finds(client, tenant_pair, path,
                                                                             param, key):
    """A specialty reached only through `office_specialties`, or a name held
    only in `office_aliases`, finds the caller's own office and never the
    other tenant's -- the link and alias reads bind org_id on the link, the
    office and the catalog row."""
    for label, mine, headers, theirs in _directions(tenant_pair):
        own = _call(client, "GET", path, headers, params={param: _term(mine, key)})
        assert own.status_code == 200, (label, own.text[:200])
        assert mine["marker"] in own.text, f"{label}: {path}?{param}= found not even the caller's own office"
        other = _call(client, "GET", path, headers, params={param: _term(theirs, key)})
        assert other.status_code == 200, (label, other.text[:200])
        for needle in _needles(theirs):
            assert needle not in other.text, f"{label}: {path}?{param}= reached {needle!r}"


def test_a_link_to_another_tenants_row_is_refused_in_each_new_table(db_session, tenant_pair):
    """The three specialty link tables carry org_id
    first in both composite keys, so a link filed under one organization
    cannot name another's practice, provider, subspecialty or specialty."""
    from sqlalchemy.exc import IntegrityError

    a, b = tenant_pair["a"], tenant_pair["b"]
    cases = [
        (PracticeSpecialty, "practice_id", a["practice"].id, b["practice"].id),
        (ProviderSpecialty, "provider_id", a["provider"].id, b["provider"].id),
        (SubspecialtySpecialty, "subspecialty_id", a["subspecialty"].id, b["subspecialty"].id),
    ]
    for model, column, a_row, b_row in cases:
        with pytest.raises(IntegrityError):
            db_session.add(model(org_id=a["org"].id, **{column: b_row,
                                                       "specialty_id": a["specialty"].id}))
            db_session.flush()
        db_session.rollback()
        with pytest.raises(IntegrityError):
            db_session.add(model(org_id=a["org"].id, **{column: a_row,
                                                       "specialty_id": b["specialty"].id}))
            db_session.flush()
        db_session.rollback()


def test_no_route_reads_the_crosswalk():
    """`core_matches` holds master ids inside a clinic (a reviewed exception);
    no router, schema or search module names it -- only the model does."""
    from pathlib import Path

    app_dir = Path(__file__).resolve().parent.parent / "app"
    naming = sorted(str(p.relative_to(app_dir)) for p in app_dir.rglob("*.py")
                    if "core_matches" in p.read_text(encoding="utf-8")
                    or "CoreMatch" in p.read_text(encoding="utf-8"))
    assert naming == ["models.py"], naming

