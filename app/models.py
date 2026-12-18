"""
ORM models.

Design choices made deliberately, against a spreadsheet's shape:

- Insurance plans are DATA (an `insurance_plans` catalog + an
  `office_insurance_status` join table), not dynamic spreadsheet columns.
  This is what lets "add/rename/remove an insurance plan" (an Advanced
  Settings feature) be a normal insert/update instead of a schema
  migration.
- Every table carries `org_id`, so many organizations' data lives in the
  same system, each scoped to its own rows (see TENANCY.md).
- `status` fields use a Y/N/U-equivalent enum (accepted/declined/unknown)
  rather than free-text, so the meaning can't drift like it can in a CSV cell.
"""
import enum
import re
import uuid

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    and_,
    event,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapper, attributes, deferred, relationship, validates

from .db import Base


def _uuid():
    return str(uuid.uuid4())


class Status(str, enum.Enum):
    accepted = "accepted"
    declined = "declined"
    unknown = "unknown"


class Role(str, enum.Enum):
    # Front-line use only: search, saved filters, CSV export, copy a provider's
    # details. No change requests, no new offices, no personal notes -- nothing
    # that feeds the back-office queue. Exists so someone helping a patient at a
    # desk can be given the directory without also being given the workflow
    # around it.
    lite = "lite"
    staff = "staff"      # + submit change requests, personal notes, mark verified
    steward = "steward"  # + approve/reject, catalog edits
    owner = "owner"       # + schema/tenant admin, snapshots/rollback


# The names these roles carry in the interface. Every user-facing sentence must
# use these, never the enum values: "steward" is a database value, and a message
# that shows it names something the reader cannot find anywhere in the product.
ROLE_LABELS = {
    Role.lite.value: "Lite",
    Role.staff.value: "Basic",
    Role.steward.value: "Advanced",
    Role.owner.value: "Master",
}


# A jsonb column on Postgres, plain JSON elsewhere (the SQLite test database).
_JSONB = JSON().with_variant(JSONB(), "postgresql")


def _in(values) -> str:
    """A SQL IN list, spelled the way the Postgres baseline spells it, so a
    check declared here reads the same as the one built in Postgres."""
    return ", ".join(f"'{v}'" for v in values)


def _core_source_index(table: str) -> Index:
    """uq_<table>_org_core_source: one tenant row per core row, so a sync from
    the core finds exactly one. Partial, since a
    row the tenant made itself has no core row."""
    where = text("core_source_id IS NOT NULL")
    return Index(f"uq_{table}_org_core_source", "org_id", "core_source_id", unique=True,
                 postgresql_where=where, sqlite_where=where)


# How a tenant may later take updates from the core. Named so the schema can
# hold them; none is built yet, and 'none' is the default. 'add_different' is
# never a default: it would replace a backline number a coordinator relies on.
CORE_SYNC_PRESETS = ("none", "fill_blanks", "newer_verified", "add_different")


# The organization code a signed-out visitor types on the code page. A
# routing label, not a password: stored in clear, null until set, unique and
# case-sensitive (`ABC` and `abc` are different codes). Shape `^[A-Za-z0-9]{2,12}$`, enforced here and by the migration's
# Postgres check.
ACCESS_CODE_RE = re.compile(r"^[A-Za-z0-9]{2,12}$")

# These can never be a code, compared
# case-insensitively, so a code in the path can never shadow a real route.
# One list: checked here, by the script that sets a code, and by an app test
# that walks the app's route set. `ui-` routes join the same check when
# they exist; a `ui-` prefix alone reserves nothing.
ACCESS_CODE_RESERVED = frozenset({
    "assets", "login", "setup", "help", "docs",
    "offices", "directory", "requests", "settings", "tickets",
    "catalog", "history", "master", "master-dashboard", "ui",
})


def is_access_code_reserved(code: str) -> bool:
    """True when `code` collides with a route name (case-insensitive)."""
    return code.lower() in ACCESS_CODE_RESERVED


def validate_access_code(value: str | None) -> str | None:
    """The one rule for `organizations.access_code`: null until set, otherwise
    the 2-12 alphanumeric shape and not a reserved word. Raises ValueError,
    so it works as a `@validates` body and as a plain check for scripts."""
    if value is None:
        return None
    if not ACCESS_CODE_RE.match(value):
        raise ValueError("An organization code is 2-12 letters and digits")
    if is_access_code_reserved(value):
        raise ValueError(f"{value!r} is reserved and cannot be an organization code")
    return value


class Organization(Base):
    __tablename__ = "organizations"
    id = Column(String, primary_key=True, default=_uuid)
    name = Column(String, nullable=False)
    slug = Column(String, nullable=False, unique=True)
    # The code-page label. Null until set; unique and
    # case-sensitive on both databases (Postgres text, SQLite BINARY collation).
    access_code = Column(String, nullable=True, unique=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # 'core' marks the one ReferralFinderX-owned dataset new tenants are copied
    # from; every clinic is a 'tenant'. A partial unique index in the migration
    # allows a single core.
    kind = Column(String, nullable=False, default="tenant", server_default="tenant")
    # Where this tenant's directory was copied from, and when. Null for a
    # tenant that started from its own list.
    seeded_from_org_id = Column(
        String, ForeignKey("organizations.id", name="fk_organizations_seeded_from_org_id"),
        nullable=True, index=True)
    seeded_at = Column(DateTime(timezone=True), nullable=True)
    core_sync = Column(String, nullable=False, default="none", server_default="none")
    # Whether an office save writes specialty links and search uses the widened specialty names
    # (`app/specialty_links.py` `save_paths_write_links`). False keeps the narrow names. The typed_tags pattern;
    # `python -m app.admin org specialty-links` switches it.
    specialty_links = Column(Boolean, nullable=False, default=False, server_default="false")
    # The per-clinic typed-tags switch. False for every organization until a
    # catch-up tool sets it true in the same transaction as the tag rows (and
    # its undo sets it false again); no route or UI writes it.
    typed_tags = Column(Boolean, nullable=False, default=False, server_default="false")
    # The map's switch. False for every organization; /me carries it, and the pins route (GET /offices/points)
    # answers 404 while it is false. A Master turns it in Master settings (PUT /map/switch, app/map_places.py, with
    # the address lookups), or the admin command `org map` alone.
    map_view = Column(Boolean, nullable=False, default=False, server_default="false")
    # One computer and one phone per person (app/user_sessions.py). False only while tools/session_limit.py has
    # switched one clinic off.
    session_limit = Column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        CheckConstraint("kind IN ('tenant', 'core')", name="ck_organizations_kind"),
        CheckConstraint(f"core_sync IN ({_in(CORE_SYNC_PRESETS)})", name="ck_organizations_core_sync"),
        Index("uq_organizations_one_core", "kind", unique=True,
              postgresql_where=text("kind = 'core'"), sqlite_where=text("kind = 'core'")),
    )

    users = relationship("User", back_populates="org")
    offices = relationship("Office", back_populates="org")

    @validates("access_code")
    def _check_access_code(self, key, value):
        return validate_access_code(value)



class User(Base):
    __tablename__ = "users"
    id = Column(String, primary_key=True, default=_uuid)
    # Indexed like every other single-column foreign key -- see
    # tests/test_fk_indexes.py.
    org_id = Column(String, ForeignKey("organizations.id"), nullable=False, index=True)
    # The login identifier -- doesn't need to resolve to a real mailbox.
    username = Column(String, nullable=False, unique=True)
    # Optional real contact email, for future use (notifications etc.) --
    # never used as the Supabase Auth identity for accounts provisioned this way.
    email = Column(String, nullable=True, unique=True)
    # The actual email Supabase Auth has on file for this account -- a
    # synthetic address derived from `username` for locally-provisioned
    # accounts, or the real `email` for accounts still on the legacy
    # email-invite flow. Kept explicit rather than re-derived, since which
    # rule applies can vary per-account as provisioning modes change over time.
    auth_email = Column(String, nullable=True, unique=True)
    display_name = Column(String, default="")
    role = Column(Enum(Role), nullable=False, default=Role.staff)
    # Supabase Auth's own user id (sub claim), once wired up -- nullable so
    # local/dev/seed users can exist before real auth is connected.
    auth_subject = Column(String, nullable=True, unique=True)
    # Hides this account's activity from the Analytics tab -- test accounts and
    # outside reviewers otherwise read as real adoption. Deliberately a *display*
    # filter: their events are still recorded and still appear in the Logs tab,
    # so excluding someone is reversible and never costs the audit trail. The
    # analytics read applies it at read time.
    analytics_excluded = Column(Boolean, nullable=False, default=False, server_default="false")
    # When this person dismissed the first-run walkthrough. Null means they have
    # not, so it runs on their next sign-in.
    #
    # Stored per account rather than in the browser deliberately: these accounts
    # are used from a clinic desktop, a laptop and sometimes a shared machine,
    # and localStorage would re-run "welcome to the app" at every one of them.
    # The timestamp rather than a boolean because "when did they see it" answers
    # a support question a flag can't -- whether someone was shown the tour
    # before or after a feature they are confused about existed.
    tutorial_dismissed_at = Column(DateTime(timezone=True), nullable=True)
    # When this person first signed in to their clinic. Stamped once by
    # app/auth.py on a clinic sign-in the hold allows (one UPDATE ... WHERE
    # first_signed_in_at IS NULL); a failed stamp never fails the sign-in.
    # Null means they have not signed in yet.
    first_signed_in_at = Column(DateTime(timezone=True), nullable=True)
    # Sessions issued before this moment are refused. Supabase's access token is
    # a stateless JWT with an hour's life, so signing out breaks the refresh
    # chain but leaves the current token working until it expires -- there was no
    # way to end a session that had been captured or left open on a shared clinic
    # machine. Comparing the token's `iat` against this column is that way, and
    # it costs nothing: the row is already loaded to resolve the account's role.
    #
    # Null means "never revoked", which is every account until someone uses it.
    sessions_valid_from = Column(DateTime(timezone=True), nullable=True)
    # The one sign-in-service
    # session (the token's `session_id`) that the person's own password change
    # kept, so the caller stays signed in while every other session is refused
    # by the cut-off above. Written only by POST /me/password-changed, right
    # after it sets the cut-off. ANY later write of `sessions_valid_from`
    # clears it (the listener below), so a Master's sign-out, a reset or a
    # break-glass never spares the kept session. Null on every other account.
    sessions_kept_session = Column(String, nullable=True)
    # Set to suspend an account without destroying it. Deletion would also
    # throw away the username, the role and the account's history, so the
    # safe operational action is kept apart from the destructive one.
    disabled_at = Column(DateTime(timezone=True), nullable=True)
    # The minute a demo invite stops working. Null on
    # every existing account and on every account that is not an invite.
    # `_usable_account` refuses the account on its next request at or past
    # this moment (401 `demo_expired`), whatever the browser does.
    expires_at = Column(DateTime(timezone=True), nullable=True)
    # Free-form client UI preferences, namespaced by feature (e.g.
    # {"search_columns": ["phone", "website"]}). Additive and nullable so it
    # rides along with the rest of the profile rather than needing its own
    # endpoint -- null means "no preferences saved yet", which for the column
    # picker means "show the default columns". Bounded on write in schemas.py
    # (MeUpdate.ui_prefs); never trusted for anything but display -- see the
    # comment there.
    ui_prefs = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    org = relationship("Organization", back_populates="users")


@event.listens_for(User.sessions_valid_from, "set")
def _a_new_cutoff_spares_no_session(target, value, oldvalue, initiator):
    """Every write of the cut-off ends the kept session's
    exemption. Only POST /me/password-changed sets a kept session, and it does
    so after setting the cut-off, so its own exemption survives this.

    The clear is flagged modified so the UPDATE always carries
    `sessions_kept_session = NULL`: SQLAlchemy skips a
    column whose new value equals the one it loaded, so a cut-off computed on a
    row loaded before a concurrent POST /me/password-changed committed would
    otherwise leave that request's kept session standing."""
    target.sessions_kept_session = None
    attributes.flag_modified(target, "sessions_kept_session")


# How complete an office's
# insurance list is, as the engine computes it ('' = not computed yet), and the
# caps on the engine's reason and a practice's main phone.
INSURANCE_COVERAGE_VALUES = ("complete", "partial", "none")
MAX_COVERAGE_REASON = 200
MAX_MAIN_PHONE = 40


class Office(Base):
    __tablename__ = "offices"
    # On the table, never named by the ORM (see the columns).
    __mapper_args__ = {"exclude_properties": ["insurance_coverage", "insurance_coverage_reason"]}
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id"), nullable=False)

    provider_name = Column(String, nullable=False)
    specialty = Column(String, default="")
    subspecialty = Column(String, default="")
    location = Column(String, default="")
    region = Column(String, default="")  # resolved county/state, denormalized for fast filtering
    phone = Column(String, default="")
    fax = Column(String, default="")
    new_patients = Column(Enum(Status), default=Status.unknown, server_default="unknown")
    pedi = Column(Enum(Status), default=Status.unknown, server_default="unknown")
    spanish = Column(Enum(Status), default=Status.unknown, server_default="unknown")
    booking_delay = Column(String, default="")
    notes = Column(Text, default="")
    # The practice's own site. Captured during enrichment, where it is the page
    # the phone and fax were read off anyway -- and it is where the next person
    # goes to check a record they do not trust.
    website = Column(String, nullable=False, default="")
    is_closed = Column(Boolean, default=False, nullable=False)
    # Written by the data engine only. The reason names source
    # classes, so it stays back-end. On the table (so a model-built database
    # has them) but not mapped (`__mapper_args__` below): no load, insert or
    # RETURNING names them, so the API also runs on a database that does not
    # have them. Showing coverage would mean mapping them and adding them to
    # the boot check.
    insurance_coverage = Column(String, nullable=False, server_default="")
    insurance_coverage_reason = Column(String, nullable=False, server_default="")

    # The normalized forms of `specialty`, `subspecialty` and
    # `location`/`region`. Both sets are live: the text columns still drive
    # parts of the application and are kept in step.
    specialty_id = Column(Integer, ForeignKey("specialties.id"), nullable=True, index=True)
    town_id = Column(Integer, ForeignKey("towns.id"), nullable=True, index=True)
    # Street address, kept apart from `location` so the town field holds only
    # towns.
    address_line = Column(String, nullable=False, default="")
    # The ZIP. It belongs to the address, not the town: one town has several.
    # Its five-digit or ZIP+4 shape is a Postgres check
    # (ck_offices_postal_code).
    postal_code = Column(String, nullable=False, default="")
    # Site names like "North Campus" that are not towns, used to tell two
    # branches in one town apart.
    site_label = Column(String, nullable=False, default="")
    # The other name of its town the office is known by ("Jamaica Plain
    # (Boston)"), a geo_places id. town_id still names the parent town.
    place_alias_id = Column(Text, ForeignKey("geo_places.id", name="fk_offices_place_alias_id"), nullable=True)
    # The office's map point, both null or both set (the checks below). Deferred, so no default SELECT names
    # them, and left out of an INSERT while unset (the mapper hook below), so a database that never has them is
    # still read and written. The pins route (GET /offices/points) names them; the boot check requires them.
    lat = deferred(Column(Float, nullable=True))
    lon = deferred(Column(Float, nullable=True))

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # Provenance. `updated_at` only says the row was written -- it moves when a
    # typo is fixed and stays put while a phone number quietly goes stale.
    # `verified_at` is the different, load-bearing claim: a human checked this
    # record against the office and it was still correct on that date. In a
    # referral directory that distinction decides whether staff can trust a
    # insurance status, so it is recorded separately and never inferred.
    verified_at = Column(DateTime(timezone=True), nullable=True)
    verified_by_id = Column(String, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)

    # The directory shape: the office is where a specialty practice works, so
    # it links to the group that runs it, the practice option it belongs to
    # and the place it is. Null until linked; every column above stays, so
    # search does not depend on the links. The practice and the facility must belong to this office's
    # group: the group is part of both composite keys below.
    group_id = Column(Integer, nullable=True)
    practice_id = Column(Integer, nullable=True)
    facility_id = Column(Integer, nullable=True)
    # The core row this tenant row was copied from. Not a foreign key on
    # purpose: a tenant row must never hold a key into another organization.
    core_source_id = Column(Integer, nullable=True)
    # The directory source's own stable id for this office (app/sources/: the `ref` of a source record), set when
    # the office was seeded from the source or a list row matched one of its records. Null for every other office.
    # One office per id in an organization (uq_offices_org_source_ref), so a seed run twice adds nothing twice,
    # and a source's findings and closures reach exactly the office that carries its id.
    source_ref = Column(String, nullable=True)
    # First human edit at this tenant, and each field it has edited since
    # ({field: first-edit timestamp}). A touched field belongs to the tenant;
    # the core never writes over it.
    touched_at = Column(DateTime(timezone=True), nullable=True)
    touched_fields = Column(_JSONB, nullable=False, default=dict, server_default=text("'{}'"))

    # The workload indexes, declared here under the same names the Postgres
    # schema uses, so a database created from the models carries them too.
    # The trigram index on provider_name is Postgres-only and stays in the
    # migration.
    __table_args__ = (
        Index("ix_offices_org_closed", "org_id", "is_closed"),
        Index("ix_offices_org_name", "org_id", "provider_name"),
        Index("ix_offices_org_specialty", "org_id", "specialty_id"),
        Index("ix_offices_org_town", "org_id", "town_id"),
        Index("ix_offices_org_verified_at", "org_id", "verified_at"),
        Index("ix_offices_place_alias_id", "place_alias_id"),
        # The map's query: "this organization, inside this box".
        Index("ix_offices_org_point", "org_id", "lat", "lon", postgresql_where=text("lat IS NOT NULL"),
              sqlite_where=text("lat IS NOT NULL")),
        CheckConstraint("lat IS NULL OR (lat >= -90 AND lat <= 90)", name="ck_offices_lat_range"),
        CheckConstraint("lon IS NULL OR (lon >= -180 AND lon <= 180)", name="ck_offices_lon_range"),
        CheckConstraint("(lat IS NULL) = (lon IS NULL)", name="ck_offices_point_pair"),
        UniqueConstraint("org_id", "id", name="uq_offices_org_id_id"),
        # DEFERRABLE INITIALLY IMMEDIATE, as in the migration: checked per
        # statement unless a transaction defers them, which is how a practice
        # and its places move to another group (an acquisition) in one go.
        ForeignKeyConstraint(
            ["org_id", "group_id"], ["directory_groups.org_id", "directory_groups.id"],
            name="fk_offices_group_id", deferrable=True, initially="IMMEDIATE"),
        ForeignKeyConstraint(
            ["org_id", "group_id", "practice_id"],
            ["practices.org_id", "practices.group_id", "practices.id"],
            name="fk_offices_practice_id", deferrable=True, initially="IMMEDIATE"),
        ForeignKeyConstraint(
            ["org_id", "group_id", "facility_id"],
            ["facilities.org_id", "facilities.group_id", "facilities.id"],
            name="fk_offices_facility_id", deferrable=True, initially="IMMEDIATE"),
        # A composite key is not checked while any column is null, so a link
        # without its group would slip past both keys above.
        CheckConstraint(
            "group_id IS NOT NULL OR (practice_id IS NULL AND facility_id IS NULL)",
            name="ck_offices_links_need_group"),
        CheckConstraint("insurance_coverage IN ('', 'complete', 'partial', 'none')",
                        name="ck_offices_insurance_coverage"),
        CheckConstraint(f"length(insurance_coverage_reason) <= {MAX_COVERAGE_REASON}",
                        name="ck_offices_insurance_coverage_reason"),
        # Each leads with its key's columns in order, and (org_id, group_id)
        # covers the group key too. Not unique: two offices of one practice may
        # share a place (two suites, two buildings of one campus).
        Index("ix_offices_org_group_practice", "org_id", "group_id", "practice_id"),
        Index("ix_offices_org_group_facility", "org_id", "group_id", "facility_id"),
        _core_source_index("offices"),
        Index("uq_offices_org_source_ref", "org_id", "source_ref", unique=True,
              postgresql_where=text("source_ref IS NOT NULL"), sqlite_where=text("source_ref IS NOT NULL")),
    )

    org = relationship("Organization", back_populates="offices")
    verified_by = relationship("User", foreign_keys=[verified_by_id])
    specialty_ref = relationship("Specialty", foreign_keys=[specialty_id])
    town = relationship("Town", foreign_keys=[town_id])
    subspecialty_links = relationship(
        "OfficeSubspecialty", cascade="all, delete-orphan",
        primaryjoin="Office.id == OfficeSubspecialty.office_id")
    closure = relationship(
        "OfficeClosure", uselist=False, cascade="all, delete-orphan",
        primaryjoin="Office.id == OfficeClosure.office_id",
        foreign_keys="OfficeClosure.office_id")
    # An approved closure whose day is still ahead (None when there is none). Read-only here:
    # rows are written by app/scheduled_closures.py; the database's ON DELETE CASCADE removes it with the office.
    scheduled_closure = relationship(
        "OfficeScheduledClosure", uselist=False, viewonly=True,
        primaryjoin="Office.id == OfficeScheduledClosure.office_id",
        foreign_keys="OfficeScheduledClosure.office_id")
    insurance_statuses = relationship(
        "OfficeInsuranceStatus", back_populates="office", cascade="all, delete-orphan"
    )
    custom_values = relationship(
        "OfficeCustomValue", back_populates="office", cascade="all, delete-orphan"
    )


class Region(Base):
    """County or state. Was a bare string repeated on every office and every
    location mapping; now a row, so it can be renamed once and carry an order."""
    __tablename__ = "regions"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id"), nullable=False)
    name = Column(String, nullable=False)
    sort_order = Column(Integer, nullable=False, default=0)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # The key region_towns points at, so an area can only hold its own
    # organization's towns.
    __table_args__ = (UniqueConstraint("org_id", "id", name="uq_regions_org_id_id"),)

    towns = relationship("Town", back_populates="region")


class Town(Base):
    """Supersedes location_mappings. `region_id` is nullable on purpose: a town
    an office uses but nobody has mapped yet is still a town, and leaving the
    row out would make the office unreachable rather than making the gap
    visible."""
    __tablename__ = "towns"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id"), nullable=False)
    # The town's name alone: "Attleboro", never "Attleboro, MA".
    name = Column(String, nullable=False)
    # Location, structured: the two-letter state (ck_towns_state, a Postgres check) and the county the
    # town lies in. Both stay '' until the residue pass fills them. A region is
    # still the organization's own filter grouping -- a county, a whole state
    # or an area such as South County.
    state = Column(String, nullable=False, default="")
    county = Column(String, nullable=False, default="")
    region_id = Column(Integer, ForeignKey("regions.id"), nullable=True)
    # The Census town this row is (geo_towns.geoid). NULL until the catch-up
    # files it; a town inserted by the app takes one.
    geoid = Column(Text, ForeignKey("geo_towns.geoid", name="fk_towns_geoid"), nullable=True)
    __table_args__ = (
        Index("ix_towns_region", "region_id"),
        # The key facilities point at, so a place can only name its own
        # organization's town.
        UniqueConstraint("org_id", "id", name="uq_towns_org_id_id"),
        # Town names repeat across states (Bristol, RI and Bristol, CT), so a
        # name is unique within its state; a town whose state is still '' is
        # unique by name alone. Only for towns not yet filed (geoid IS NULL); a
        # filed town is unique by its geoid (PA alone has 238 names on two or more
        # towns of one state).
        Index("uq_towns_org_state_name", "org_id", "state", func.lower(text("name")), unique=True,
              postgresql_where=text("geoid IS NULL"), sqlite_where=text("geoid IS NULL")),
        Index("uq_towns_org_geoid", "org_id", "geoid", unique=True,
              postgresql_where=text("geoid IS NOT NULL"), sqlite_where=text("geoid IS NOT NULL")),
        Index("ix_towns_geoid", "geoid"),
    )
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    region = relationship("Region", back_populates="towns")


class Specialty(Base):
    """A catalog row rather than whatever the office rows happen to contain,
    so renaming one is one write rather than hundreds, and there is somewhere
    to hang a sort order or an abbreviation."""
    __tablename__ = "specialties"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id"), nullable=False)
    name = Column(String, nullable=False)
    abbreviation = Column(String, nullable=False, default="")
    sort_order = Column(Integer, nullable=False, default=0)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # the shared vocabulary key.
    vocab_key = Column(String, nullable=True)

    # The key practices, providers and tags point at, so they can only name
    # their own organization's specialty.
    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_specialties_org_id_id"),
        Index("uq_specialties_org_vocab_key", "org_id", "vocab_key", unique=True,
              postgresql_where=text("vocab_key IS NOT NULL"),
              sqlite_where=text("vocab_key IS NOT NULL")),
    )

    subspecialties = relationship("Subspecialty", back_populates="specialty")


class Subspecialty(Base):
    """Replaces the comma-joined cell on Office.

    `specialty_id` is the precision this overhaul was asked for: where a
    subspecialty only ever occurs under one specialty it is scoped to it, so the
    UI can offer just the relevant ones. It stays null for the genuinely
    cross-cutting values -- Massage Therapy appears under four specialties, and
    recording a single parent for it would be inventing a fact.
    """
    __tablename__ = "subspecialties"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id"), nullable=False)
    name = Column(String, nullable=False)
    specialty_id = Column(Integer, ForeignKey("specialties.id"), nullable=True)
    # the shared vocabulary key.
    vocab_key = Column(String, nullable=True)
    __table_args__ = (
        Index("ix_subspecialties_specialty", "specialty_id"),
        # The key a subspecialty tag points at.
        UniqueConstraint("org_id", "id", name="uq_subspecialties_org_id_id"),
        Index("uq_subspecialties_org_vocab_key", "org_id", "vocab_key", unique=True,
              postgresql_where=text("vocab_key IS NOT NULL"),
              sqlite_where=text("vocab_key IS NOT NULL")),
    )
    sort_order = Column(Integer, nullable=False, default=0)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    specialty = relationship("Specialty", back_populates="subspecialties")


class OfficeSubspecialty(Base):
    __tablename__ = "office_subspecialties"
    office_id = Column(Integer, ForeignKey("offices.id", ondelete="CASCADE"), primary_key=True)
    subspecialty_id = Column(
        Integer, ForeignKey("subspecialties.id", ondelete="CASCADE"), primary_key=True)
    __table_args__ = (Index("ix_office_subspecialties_sub", "subspecialty_id"),)


class OfficeSpecialty(Base):
    """One specialty an office offers. An office may offer several; the main
    one is also kept in `Office.specialty` / `specialty_id`, written in
    the same transaction by `app.specialty_links.set_specialties`. Tenant
    scoped like `OfficeTag` -- `org_id` is part of the key and of both
    foreign keys, so a link can only join an office and a catalog row of its
    own organization."""
    __tablename__ = "office_specialties"
    org_id = Column(String, ForeignKey("organizations.id", name="fk_office_specialties_org_id"), primary_key=True)
    office_id = Column(Integer, primary_key=True)
    specialty_id = Column(Integer, primary_key=True)
    is_main = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    position = Column(SmallInteger, nullable=False, default=0, server_default=text("0"))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    # When set, this offering ended; an ended link can
    # never be main (the check below), so the live `WHERE is_main` index
    # already means "one live main".
    ended_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "office_id"], ["offices.org_id", "offices.id"],
            name="fk_office_specialties_office_id", ondelete="CASCADE"),
        # CASCADE: a catalog delete never fails on a link; the catalog routes
        # move or drop links themselves first.
        ForeignKeyConstraint(
            ["org_id", "specialty_id"], ["specialties.org_id", "specialties.id"],
            name="fk_office_specialties_specialty_id", ondelete="CASCADE"),
        CheckConstraint("position >= 0", name="ck_office_specialties_position"),
        CheckConstraint("ended_at IS NULL OR NOT is_main", name="ck_office_specialties_ended_not_main"),
        Index("uq_office_specialties_one_main", "org_id", "office_id", unique=True,
              postgresql_where=text("is_main"), sqlite_where=text("is_main")),
        Index("ix_office_specialties_org_specialty", "org_id", "specialty_id"),
    )


class PracticeSpecialty(Base):
    """One specialty a practice offers (office_specialties' shape plus
    `ended_at`). The practice's main one is also kept in
    `Practice.specialty_id`, written in the same transaction by
    `app.specialty_links.set_specialty_ids`. Tenant scoped like
    `OfficeSpecialty`: `org_id` is part of the key and of both foreign keys."""
    __tablename__ = "practice_specialties"
    org_id = Column(String, ForeignKey("organizations.id", name="fk_practice_specialties_org_id"), primary_key=True)
    practice_id = Column(Integer, primary_key=True)
    specialty_id = Column(Integer, primary_key=True)
    is_main = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    position = Column(SmallInteger, nullable=False, default=0, server_default=text("0"))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    ended_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "practice_id"], ["practices.org_id", "practices.id"],
            name="fk_practice_specialties_practice_id", ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["org_id", "specialty_id"], ["specialties.org_id", "specialties.id"],
            name="fk_practice_specialties_specialty_id", ondelete="CASCADE"),
        CheckConstraint("position >= 0", name="ck_practice_specialties_position"),
        CheckConstraint("ended_at IS NULL OR NOT is_main", name="ck_practice_specialties_ended_not_main"),
        Index("uq_practice_specialties_one_main", "org_id", "practice_id", unique=True,
              postgresql_where=text("is_main"), sqlite_where=text("is_main")),
        Index("ix_practice_specialties_org_specialty", "org_id", "specialty_id"),
    )


class ProviderSpecialty(Base):
    """One specialty a provider offers (office_specialties' shape plus
    `ended_at`). The provider's main one is also kept in
    `Provider.specialty_id`. Tenant scoped like `OfficeSpecialty`."""
    __tablename__ = "provider_specialties"
    org_id = Column(String, ForeignKey("organizations.id", name="fk_provider_specialties_org_id"), primary_key=True)
    provider_id = Column(Integer, primary_key=True)
    specialty_id = Column(Integer, primary_key=True)
    is_main = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    position = Column(SmallInteger, nullable=False, default=0, server_default=text("0"))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    ended_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "provider_id"], ["providers.org_id", "providers.id"],
            name="fk_provider_specialties_provider_id", ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["org_id", "specialty_id"], ["specialties.org_id", "specialties.id"],
            name="fk_provider_specialties_specialty_id", ondelete="CASCADE"),
        CheckConstraint("position >= 0", name="ck_provider_specialties_position"),
        CheckConstraint("ended_at IS NULL OR NOT is_main", name="ck_provider_specialties_ended_not_main"),
        Index("uq_provider_specialties_one_main", "org_id", "provider_id", unique=True,
              postgresql_where=text("is_main"), sqlite_where=text("is_main")),
        Index("ix_provider_specialties_org_specialty", "org_id", "specialty_id"),
    )


class SubspecialtySpecialty(Base):
    """One specialty a subspecialty belongs under (office_specialties' shape
    plus `ended_at`). The main one is also kept in
    `Subspecialty.specialty_id`. Tenant scoped like `OfficeSpecialty`."""
    __tablename__ = "subspecialty_specialties"
    org_id = Column(String, ForeignKey("organizations.id", name="fk_subspecialty_specialties_org_id"),
                    primary_key=True)
    subspecialty_id = Column(Integer, primary_key=True)
    specialty_id = Column(Integer, primary_key=True)
    is_main = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    position = Column(SmallInteger, nullable=False, default=0, server_default=text("0"))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    ended_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "subspecialty_id"], ["subspecialties.org_id", "subspecialties.id"],
            name="fk_subspecialty_specialties_subspecialty_id", ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["org_id", "specialty_id"], ["specialties.org_id", "specialties.id"],
            name="fk_subspecialty_specialties_specialty_id", ondelete="CASCADE"),
        CheckConstraint("position >= 0", name="ck_subspecialty_specialties_position"),
        CheckConstraint("ended_at IS NULL OR NOT is_main", name="ck_subspecialty_specialties_ended_not_main"),
        Index("uq_subspecialty_specialties_one_main", "org_id", "subspecialty_id", unique=True,
              postgresql_where=text("is_main"), sqlite_where=text("is_main")),
        Index("ix_subspecialty_specialties_org_specialty", "org_id", "specialty_id"),
    )


class OfficeClosure(Base):
    """Why and when an office closed.

    Closure used to be expressed by editing the provider name -- every closed
    record carried a `zz` prefix or a `CLOSED` suffix so it sorted to the
    bottom, which corrupted the name and broke search for the real practice.
    The office row stays in `offices` with `is_closed` set; this table holds the
    detail, so notes, insurance status and change-request history survive a
    closure and reopening is deleting one row.
    """
    __tablename__ = "office_closures"
    office_id = Column(Integer, ForeignKey("offices.id", ondelete="CASCADE"), primary_key=True)
    closed_on = Column(Date, nullable=True)
    reason = Column(Text, nullable=False, default="")
    # Where the practice went, when it was absorbed rather than shut.
    successor_office_id = Column(Integer, ForeignKey("offices.id"), nullable=True, index=True)
    recorded_by_id = Column(String, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    recorded_at = Column(DateTime(timezone=True), server_default=func.now())
    notes = Column(Text, nullable=False, default="")

    recorded_by = relationship("User", foreign_keys=[recorded_by_id])


class OfficeScheduledClosure(Base):
    """A closure a steward approved for a day still ahead.

    One row per office at most. The office stays open (`is_closed` false, no
    `office_closures` row) until the hourly pass (app/scheduled_closures.py)
    applies it on `effective_on`, Eastern, through the same closing write an
    approval makes, then deletes this row. Text-free on purpose: the reason,
    notes and successor stay on the approved request's payload, where they were
    screened at the door, and the pass reads them from there. Clinic-local only;
    nothing here reaches the core directory.
    """
    __tablename__ = "office_scheduled_closures"
    office_id = Column(Integer, ForeignKey("offices.id", ondelete="CASCADE"), primary_key=True)
    org_id = Column(String, ForeignKey("organizations.id"), nullable=False, index=True)
    effective_on = Column(Date, nullable=False, index=True)
    change_request_id = Column(String, ForeignKey("change_requests.id", ondelete="SET NULL"), nullable=True,
                               index=True)
    approved_by_id = Column(String, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    approved_at = Column(DateTime(timezone=True), nullable=True)

    approved_by = relationship("User", foreign_keys=[approved_by_id])


# Where an office's map point came from (`office_points.source`): a directory source's own point, the U.S. Census
# Bureau's geocoder, or a person. '' while the office has no point.
POINT_SOURCES = ("", "directory", "census", "person")
# Where an office stands with its point: placed, waiting to be looked up, or not placed (with a reason).
POINT_STATUSES = ("placed", "waiting", "unplaced")
# Why an office has no point (app/map_places.py `REASONS` says each in words).
POINT_REASONS = ("", "no_street", "po_box", "no_state", "no_town", "no_match", "tie", "disagrees", "zip_differs",
                 "removed", "unreadable")


class OfficePoint(Base):
    """Where an office's map point came from, and where its address lookup stands (app/map_places.py).

    One row per open office of an organization whose address lookups are on, written only by the lookup pass. The
    point itself stays on the office (`offices.lat`/`lon`); this row says whose it is, so a later run never
    overwrites a better one: a Census point is cleared and asked again when the address changes, a directory
    source's or a person's stays. `address_key` is a hash of the address as it is sent (street without its unit,
    town, state, ZIP), never the address. `claim` and `claimed_until` mark the rows one pass is sending, so two
    server processes never send the same row twice; a claim that outlives its time (a restart) is taken again.
    No name is stored. One answer from the service may be: when the Census Bureau's closest match is in the same
    state but has another ZIP (`zip_differs`), its matched street address and point are kept as a suggestion
    (`suggest_*`) that a person may take; it is never a pin. `check_place` marks a person's point whose office's
    address changed since. `undo_state` holds the row and point as they were before the last change a person made, so
    that change can be undone once."""
    __tablename__ = "office_points"
    office_id = Column(Integer, primary_key=True)
    org_id = Column(String, ForeignKey("organizations.id", name="fk_office_points_org_id"), nullable=False)
    status = Column(String, nullable=False, default="waiting")
    source = Column(String, nullable=False, default="")
    reason = Column(String, nullable=False, default="")
    address_key = Column(String, nullable=False, default="")
    attempts = Column(Integer, nullable=False, default=0)
    next_try_at = Column(DateTime(timezone=True), nullable=True)
    claim = Column(String, nullable=True)
    claimed_until = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now())
    suggest_address = Column(String, nullable=False, default="", server_default="")
    suggest_lat = Column(Float, nullable=True)
    suggest_lon = Column(Float, nullable=True)
    check_place = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    undo_state = Column(JSON, nullable=True)

    __table_args__ = (
        # org_id first: the database refuses a row that pairs one clinic with another's office.
        ForeignKeyConstraint(["org_id", "office_id"], ["offices.org_id", "offices.id"],
                             name="fk_office_points_office_id", ondelete="CASCADE"),
        Index("uq_office_points_org_office", "org_id", "office_id", unique=True),
        Index("ix_office_points_org_status", "org_id", "status"),
        Index("ix_office_points_claim", "claim"),
        CheckConstraint(f"status IN ({_in(POINT_STATUSES)})", name="ck_office_points_status"),
        CheckConstraint(f"source IN ({_in(POINT_SOURCES)})", name="ck_office_points_source"),
        CheckConstraint(f"reason IN ({_in(POINT_REASONS)})", name="ck_office_points_reason"),
        CheckConstraint("status <> 'placed' OR source <> ''", name="ck_office_points_placed_source"),
        CheckConstraint("status = 'unplaced' OR reason = ''", name="ck_office_points_reason_unplaced"),
        CheckConstraint("(suggest_lat IS NULL) = (suggest_lon IS NULL)", name="ck_office_points_suggest_pair"),
    )


# Why the last batch did not come back (`map_lookups.problem`): '' when it did.
LOOKUP_PROBLEMS = ("", "unreachable", "busy", "refused", "bad_answer", "partial")


class MapLookup(Base):
    """One organization's map switch as a Master turned it in the app, and how its address lookups stand.

    `lookups_on` is the consent: while it is false, no address of the clinic is sent anywhere. The Master settings
    switch turns it and `organizations.map_view` on and off together. `problem` and `retry_at` say why the last
    batch did not come back and when the next one goes (app/map_places.py), so the page can say so plainly."""
    __tablename__ = "map_lookups"
    org_id = Column(String, ForeignKey("organizations.id", name="fk_map_lookups_org_id", ondelete="CASCADE"),
                    primary_key=True)
    lookups_on = Column(Boolean, nullable=False, default=False, server_default="false")
    switched_at = Column(DateTime(timezone=True), nullable=True)
    switched_by_id = Column(String, ForeignKey("users.id", name="fk_map_lookups_switched_by_id", ondelete="SET NULL"),
                            nullable=True, index=True)
    problem = Column(String, nullable=False, default="", server_default="")
    retry_at = Column(DateTime(timezone=True), nullable=True)
    last_sent_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(f"problem IN ({_in(LOOKUP_PROBLEMS)})", name="ck_map_lookups_problem"),
    )


class UserSession(Base):
    """One row per sign-in session of a clinic account, keyed by the sign-in
    service's own `session_id` (a token refresh keeps it).

    Recorded on the session's first full sign-in request (app/user_sessions.py). A newer session of the same
    `device_kind` ends the older ones of that person (`ended_at`, `end_reason`), and the ended session's next
    request is refused `signed_in_elsewhere`. Ended rows are kept 400 days, so an ended session never counts as new
    again; live rows unused for 30 days are deleted.
    A session also ends on the server at POST /me/sign-out (`signed_out`), after
    `CLINIC_SESSION_IDLE_MINUTES` without a request (`idle`), or `CLINIC_SESSION_MAX_HOURS` after its password
    sign-in (`time_limit`); app/user_sessions.py.
    Stores a network prefix and a short browser label only, never the address or the whole user agent.
    """
    __tablename__ = "user_sessions"
    __table_args__ = (
        CheckConstraint("device_kind IN ('computer', 'phone')", name="ck_user_sessions_device_kind"),
        # Ended elsewhere, signed out, idle, or 12 hours since sign-in.
        CheckConstraint("end_reason IS NULL OR end_reason IN ('signed_in_elsewhere', 'signed_out', 'idle', "
                        "'time_limit')",
                        name="ck_user_sessions_end_reason"),
        Index("ix_user_sessions_user_kind_live", "user_id", "device_kind", "ended_at"),
        Index("ix_user_sessions_last_seen_at", "last_seen_at"),
    )
    session_id = Column(String, primary_key=True)
    user_id = Column(String, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    org_id = Column(String, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    device_kind = Column(String, nullable=False)
    signed_in_at = Column(DateTime(timezone=True), nullable=False)
    first_seen_at = Column(DateTime(timezone=True), nullable=False)
    last_seen_at = Column(DateTime(timezone=True), nullable=False)
    network = Column(String, nullable=False, default="", server_default="")
    browser = Column(String, nullable=False, default="", server_default="")
    ended_at = Column(DateTime(timezone=True), nullable=True)
    end_reason = Column(String, nullable=True)


class SignInSetupLink(Base):
    """A single-use setup link: how an account is linked to a person's identity
    at the clinic's own identity system (`AUTH_PROVIDER=oidc`; app/sign_in_links.py).

    Issued by a Master (adding a person, or a new link for one) or by the server's
    admin command (`bootstrap`, `recover setup-link`). Only the SHA-256 of the
    code is kept, never the code. `address` is the address the account was
    added with: the token that redeems the link must carry the same one.
    `used_at` is set once, by one conditional update, so two people racing
    one link have one winner. A newer link for the same account ends the
    older ones (`expires_at` moved to the moment it was issued).
    """
    __tablename__ = "sign_in_setup_links"
    id = Column(String, primary_key=True, default=_uuid)
    user_id = Column(String, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    org_id = Column(String, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    code_hash = Column(String, nullable=False, unique=True)
    address = Column(String, nullable=False)
    issued_by_id = Column(String, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=False)
    used_at = Column(DateTime(timezone=True), nullable=True)


class InsurancePlan(Base):
    __tablename__ = "insurance_plans"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id"), nullable=False)
    name = Column(String, nullable=False)
    sort_order = Column(Integer, default=0)
    # The line node of the insurance tree this plan is
    # (NULL: a plan typed before the standard lists; a clinic option is always a LINE node, never an insurer,
    # network or product node), hidden instead of deleted (a hidden plan keeps its rows and is left out of every
    # clinic read), and when the clinic added it from the list.
    insurance_node_id = Column(Text, ForeignKey("insurance_nodes.id", name="fk_insurance_plans_insurance_node_id"),
                               nullable=True, index=True)
    hidden = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    added_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("org_id", "name", name="uq_insurance_plan_org_name"),
        Index("uq_insurance_plans_org_insurance_node", "org_id", "insurance_node_id", unique=True,
              postgresql_where=text("insurance_node_id IS NOT NULL"),
              sqlite_where=text("insurance_node_id IS NOT NULL")),
    )

    office_statuses = relationship(
        "OfficeInsuranceStatus", back_populates="plan", cascade="all, delete-orphan"
    )
    insurance_node = relationship("InsuranceNode")


class OfficeInsuranceStatus(Base):
    __tablename__ = "office_insurance_status"
    office_id = Column(Integer, ForeignKey("offices.id"), primary_key=True)
    plan_id = Column(Integer, ForeignKey("insurance_plans.id"), primary_key=True)
    __table_args__ = (
        Index("ix_ois_plan_status", "plan_id", "status"),
    )
    status = Column(Enum(Status), nullable=False, default=Status.unknown)
    # Insurance provenance: the UTC calendar date the data engine last
    # verified this status. Deferred, so a database that does not have the
    # column still serves the office list: the column is never in the default SELECT, and the
    # serializer only reads it once the catalog check has seen it there.
    # An unset date is also left out of INSERT (see the mapper hook below).
    # SQLAlchemy would otherwise bind an explicit NULL, and that INSERT
    # fails on a database that does not have the column. A real date is
    # still written where the column exists.
    verified_at = deferred(Column(Date, nullable=True))

    office = relationship("Office", back_populates="insurance_statuses")
    plan = relationship("InsurancePlan", back_populates="office_statuses")


@event.listens_for(Mapper, "after_configured")
def _omit_null_insurance_date_from_insert():
    """Leave an unset per-plan date out of INSERT.

    The ORM binds an explicit NULL for every mapped column with no default
    (`Mapper._insert_cols_as_none`). On a database without this column,
    that NULL makes the insert fail. Dropping the name here keeps
    an unset date off the statement. A date that was actually set is still
    written. Applied again each time mappers are configured.
    """
    mapper = OfficeInsuranceStatus.__mapper__
    table = OfficeInsuranceStatus.__table__
    current = mapper._insert_cols_as_none
    cols = current.get(table)
    omitted = {"verified_at"}
    if not cols or not (omitted & set(cols)):
        return
    mapper.__dict__["_insert_cols_as_none"] = {
        key: (frozenset(name for name in names if name not in omitted)
              if key is table else names)
        for key, names in current.items()
    }


@event.listens_for(Mapper, "after_configured")
def _omit_unset_point_from_insert():
    """Leave an unset `offices.lat` / `offices.lon` out of INSERT, the same way as above. The core directory
    database never has the two columns, and tools that write offices there use this model; a point that was
    actually set is still written."""
    mapper = Office.__mapper__
    table = Office.__table__
    current = mapper._insert_cols_as_none
    cols = current.get(table)
    omitted = {"lat", "lon"}
    if not cols or not (omitted & set(cols)):
        return
    mapper.__dict__["_insert_cols_as_none"] = {
        key: (frozenset(name for name in names if name not in omitted)
              if key is table else names)
        for key, names in current.items()
    }


class InsuranceStatusSource(Base):
    """One citation behind one office_insurance_status row.

    Lives on the core directory database only: no copy into a clinic carries
    it, and no route ever selects it for a response -- the only thing a
    response may say is the latest `verified_at` date, through
    `serializers._insurance_verified`. The data engine's schema owns the
    table; this model mirrors it so the test suite can plant source rows and
    prove they never surface.
    """
    __tablename__ = "insurance_status_sources"
    # Integer, not the engine schema's bigserial: SQLite only auto-assigns
    # an INTEGER PRIMARY KEY, and the suite builds this table from the model.
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id"), nullable=False)
    office_id = Column(Integer, ForeignKey("offices.id"), nullable=False)
    plan_id = Column(Integer, ForeignKey("insurance_plans.id"), nullable=False)
    source_class = Column(String, nullable=False)
    source_url = Column(String, nullable=False)
    quote = Column(Text, nullable=False)
    fetched_at = Column(DateTime(timezone=True), nullable=False)
    batch_id = Column(String, nullable=False)

    __table_args__ = (
        # The engine migration's own parent check: a citation always names a
        # status row. RESTRICT, so a cited status cannot be dropped by
        # accident. (The single-column keys above exist so the generic
        # test seeders can resolve each side; the pair is the real parent.)
        ForeignKeyConstraint(
            ["office_id", "plan_id"],
            ["office_insurance_status.office_id", "office_insurance_status.plan_id"],
            name="fk_insurance_status_sources_status", ondelete="RESTRICT"),
        Index("ix_insurance_status_sources_org", "org_id"),
        Index("ix_insurance_status_sources_office_plan", "office_id", "plan_id"),
        Index("ix_insurance_status_sources_plan", "plan_id"),
        Index("ix_insurance_status_sources_batch", "batch_id"),
    )


# ─── The insurance tree ─────────────────────────────────────────────────────
# Global (no org_id), loaded from the vendored engine file (app/insurer_reference.py verifies it); row level security on with no policy and no grant, as the geography reference has it. Levels
# insurer > line > network > product: a line node is a clinic option (insurance_plans.insurance_node_id); network
# and product nodes come later from public catalogs, with their official ids.

from sqlalchemy.dialects.postgresql import ARRAY as _PG_ARRAY  # noqa: E402

INSURER_LINE_NAMES = ("Commercial", "Medicaid", "Medicare", "Duals")
INSURER_LINE_KINDS = ("carrier", "program")
INSURANCE_NODE_LEVELS = ("insurer", "line", "network", "product")
INSURANCE_ANSWER_STATUSES = ("accepted", "declined", "unknown")


class InsuranceNode(Base):
    __tablename__ = "insurance_nodes"
    id = Column(Text, primary_key=True)
    parent_id = Column(Text, ForeignKey("insurance_nodes.id", name="fk_insurance_nodes_parent_id"), nullable=True,
                       index=True)
    level = Column(Text, nullable=False)
    name = Column(Text, nullable=False)
    insurer = Column(Text, nullable=False)
    line = Column(Text, nullable=True)
    kind = Column(Text, nullable=False)
    states = Column(_PG_ARRAY(Text).with_variant(JSON(), "sqlite"), nullable=False, server_default=text("'{}'"))
    official_ids = Column(_JSONB, nullable=False, default=dict, server_default=text("'{}'"))

    __table_args__ = (
        UniqueConstraint("level", "name", name="uq_insurance_nodes_level_name"),
        CheckConstraint("level IN ('insurer', 'line', 'network', 'product')", name="ck_insurance_nodes_level"),
        CheckConstraint("(level = 'insurer') = (parent_id IS NULL)", name="ck_insurance_nodes_parent"),
        CheckConstraint("kind IN ('carrier', 'program')", name="ck_insurance_nodes_kind"),
        CheckConstraint("line IS NULL OR line IN ('Commercial', 'Medicaid', 'Medicare', 'Duals')",
                        name="ck_insurance_nodes_line"),
    )


class OfficeInsuranceNodeAnswer(Base):
    """An office's answer on an insurance node other than a line (insurer, network, product). Stored once,
    never fanned out to the lines below it: app/insurance_tree.py rolls it up at read time. A line-level answer stays
    the plan's office_insurance_status row. Tenant scoped like office_specialties: org_id is part of the office key,
    so an answer can only name an office of its own organization. Touch key `insurance_node:<node_id>`. Row level
    security on with no policy, like office_insurance_status."""
    __tablename__ = "office_insurance_node_answers"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id", name="fk_office_insurance_node_answers_org_id"),
                    nullable=False)
    office_id = Column(Integer, nullable=False)
    node_id = Column(Text, ForeignKey("insurance_nodes.id", name="fk_office_insurance_node_answers_node_id"),
                     nullable=False, index=True)
    status = Column(Text, nullable=False)
    verified_at = Column(Date, nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "office_id"], ["offices.org_id", "offices.id"],
            name="fk_office_insurance_node_answers_office_id", ondelete="CASCADE"),
        UniqueConstraint("office_id", "node_id", name="uq_office_insurance_node_answers_office_node"),
        Index("ix_office_insurance_node_answers_org_office", "org_id", "office_id"),
        CheckConstraint("status IN ('accepted', 'declined', 'unknown')",
                        name="ck_office_insurance_node_answers_status"),
    )


class InsurerReference(Base):
    __tablename__ = "insurer_reference"
    version = Column(Text, primary_key=True)
    sha256 = Column(Text, nullable=False)
    loaded_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CustomColumn(Base):
    """Non-insurance free-text columns an org can define (e.g. 'Procedures')."""
    __tablename__ = "custom_columns"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id"), nullable=False)
    name = Column(String, nullable=False)

    __table_args__ = (UniqueConstraint("org_id", "name", name="uq_custom_column_org_name"),)

    office_values = relationship(
        "OfficeCustomValue", back_populates="column", cascade="all, delete-orphan"
    )


class OfficeCustomValue(Base):
    __tablename__ = "office_custom_values"
    office_id = Column(Integer, ForeignKey("offices.id"), primary_key=True)
    column_id = Column(Integer, ForeignKey("custom_columns.id"), primary_key=True, index=True)
    value = Column(Text, default="")

    office = relationship("Office", back_populates="custom_values")
    column = relationship("CustomColumn", back_populates="office_values")


class LocationMapping(Base):
    __tablename__ = "location_mappings"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id"), nullable=False)
    town = Column(String, nullable=False)
    region = Column(String, nullable=False)

    __table_args__ = (UniqueConstraint("org_id", "town", name="uq_location_org_town"),)


# ---------------------------------------------------------------------------
# The data engine's geography reference, global (no org_id), loaded from app/data/geo/ and read by every clinic; and a
# clinic's own areas as sets of its towns. Row level security on, no policies
# and no grant to the API roles, as the other global tables.
# ---------------------------------------------------------------------------

class GeoCounty(Base):
    """A county (5-digit FIPS); in CT, a planning region."""
    __tablename__ = "geo_counties"
    id = Column(Text, primary_key=True)
    state = Column(Text, nullable=False)
    name = Column(Text, nullable=False)


class GeoTown(Base):
    """A Census town: county subdivision (10-digit geoid), or the MD/DE place (7 digits)."""
    __tablename__ = "geo_towns"
    geoid = Column(Text, primary_key=True)
    state = Column(Text, nullable=False)
    name = Column(Text, nullable=False)
    display = Column(Text, nullable=False)
    # display + ", <County>" when the name repeats in its state.
    label = Column(Text, nullable=False)
    kind = Column(Text, nullable=False)
    county_id = Column(Text, ForeignKey("geo_counties.id", name="fk_geo_towns_county_id"), nullable=False)
    # "Which Census town carries this name": one indexed lookup (app/geo_filter.py).
    __table_args__ = (Index("ix_geo_towns_county_id", "county_id"),
                      Index("ix_geo_towns_lower_name", func.lower(text("name"))),
                      Index("ix_geo_towns_lower_label", func.lower(text("label"))))


class GeoPlace(Base):
    """An other name of one town ("Jamaica Plain (Boston)"). id = '<geoid>:<key with spaces as ->'."""
    __tablename__ = "geo_places"
    id = Column(Text, primary_key=True)
    state = Column(Text, nullable=False)
    key = Column(Text, nullable=False)
    name = Column(Text, nullable=False)
    card = Column(Text, nullable=False)
    kind = Column(Text, nullable=False)
    # 'name': the name decides alone; 'zip': it needs the office's ZIP.
    scope = Column(Text, nullable=False)
    geoid = Column(Text, ForeignKey("geo_towns.geoid", name="fk_geo_places_geoid"), nullable=False)
    __table_args__ = (
        UniqueConstraint("state", "key", "geoid", name="uq_geo_places_state_key_geoid"),
        Index("ix_geo_places_geoid", "geoid"),
    )


class GeoReference(Base):
    """The reference version loaded into the three tables above (one row)."""
    __tablename__ = "geo_reference"
    version = Column(Text, primary_key=True)
    sha256 = Column(Text, nullable=False)
    loaded_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class TownCenter(Base):
    """Where the map measures a town from: the internal point of the town's Census place (U.S. Census Bureau,
    public domain). Shared reference data, like the geography tables above: no organization owns a row. Loaded by
    `python -m app.admin db load-town-centers` (docs/map.md); app/town_centers.py matches a town to its row, and
    GET /offices/points sends that point as an office's `townCenter`. `geoid` is the Census GEOID the file gives
    for the place (7 digits: state and place code)."""
    __tablename__ = "town_centers"
    geoid = Column(Text, primary_key=True)
    state = Column(Text, nullable=False)
    name = Column(Text, nullable=False)
    lat = Column(Float, nullable=False)
    lon = Column(Float, nullable=False)
    __table_args__ = (
        CheckConstraint("lat >= -90 AND lat <= 90", name="ck_town_centers_lat"),
        CheckConstraint("lon >= -180 AND lon <= 180", name="ck_town_centers_lon"),
        Index("ix_town_centers_state_name", "state", "name"),
    )


class RegionTown(Base):
    """A town in one of the clinic's own areas (regions). Both keys carry the
    organization, so an area holds only its own organization's towns; deleting
    the area deletes its rows."""
    __tablename__ = "region_towns"
    org_id = Column(Text, nullable=False)
    region_id = Column(Integer, primary_key=True)
    town_id = Column(Integer, primary_key=True)
    __table_args__ = (
        ForeignKeyConstraint(["org_id", "region_id"], ["regions.org_id", "regions.id"],
                             name="fk_region_towns_region", ondelete="CASCADE"),
        ForeignKeyConstraint(["org_id", "town_id"], ["towns.org_id", "towns.id"], name="fk_region_towns_town"),
        Index("ix_region_towns_org_region", "org_id", "region_id"),
        Index("ix_region_towns_org_town", "org_id", "town_id"),
    )


# Change-request rows that were never proposed or reviewed by a person: a
# steward's direct save, a fill the data engine staged and applied
# (`harvest_apply`), and the ages seed's own write into a clinic's copy. All
# three belong to Directory history and to nothing else -- the review queue,
# "my requests" and every request-count insight skip them. `clinic_list`, an
# office onboarding added from the clinic's own list, joins them (history
# only; never a person, never the engine). `directory_seed`, an office
# the seed command added from a directory source (app/sources/seed.py), is history only too.
UNREVIEWED_CHANGE_TYPES = ("direct_edit", "harvest_apply", "clinic_seed", "clinic_list", "directory_seed")


class ChangeRequest(Base):
    __tablename__ = "change_requests"
    id = Column(String, primary_key=True, default=_uuid)
    org_id = Column(String, ForeignKey("organizations.id"), nullable=False, index=True)
    # Nullable because the request outlives its submitter: a change request is a
    # decision about org data, so deleting the account nulls this rather than
    # taking the request (or its history) with it.
    submitted_by = Column(String, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    change_type = Column(String, nullable=False)  # "update", "add_office", "add_offices" (several sites in one request), "bulk_update"
    office_id = Column(Integer, ForeignKey("offices.id"), nullable=True, index=True)  # null for add_office and bulk_update
    # For bulk_update: every office the one request covers. A chain changing its
    # fax across 20 sites is one decision for a steward, not twenty identical
    # ones -- so the request models the decision rather than the row it touches.
    office_ids = Column(JSON, nullable=True)
    payload = Column(JSON, nullable=False)  # {field: new_value, ...}
    changes_summary = Column(Text, default="")
    # Why a steward turned the request down, if they said. Empty string ("not
    # given"), never null -- same convention as every other text column.
    rejection_reason = Column(Text, nullable=False, default="", server_default="")
    status = Column(String, nullable=False, default="Pending")  # Pending / Approved / Rejected / Withdrawn
    processed_by = Column(String, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    processed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())




class TextFlag(Base):
    """One row per clinic free-text value that tripped the fixed rule list in `app/text_flag.py`.

    Written by the flush hook `app/text_flag_screen.py` in the same transaction as the save, which is
    never refused and keeps the text as typed. The row holds no copy of the text: where it is
    (`table_name`, `record_key`, `field`), which organization, and which rules. Nothing here is served to
    any clinic; whoever runs the installation reads the table directly."""
    __tablename__ = "text_flags"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id", name="fk_text_flags_org_id"), nullable=True)
    table_name = Column(String, nullable=False)
    record_key = Column(String, nullable=False, default="", server_default="")
    field = Column(String, nullable=False)
    rule = Column(String, nullable=False)
    rules = Column(String, nullable=False, default="", server_default="")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        Index("ix_text_flags_org_id", "org_id"),
    )


class PersonalNote(Base):
    __tablename__ = "personal_notes"
    id = Column(Integer, primary_key=True, autoincrement=True)
    # CASCADE: a personal note is private to its author -- nobody else can read
    # it, so a note without its owner is unreachable storage, not a record.
    user_id = Column(String, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    office_id = Column(Integer, ForeignKey("offices.id"), nullable=False, index=True)
    text = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # Set only when the note is actually edited, so the UI can distinguish
    # "written then" from "written then, revised since" -- unlike Office where
    # updated_at moves on every write, a note that was never touched reads null.
    updated_at = Column(DateTime(timezone=True), nullable=True)


class UsageEvent(Base):
    __tablename__ = "usage_events"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id"), nullable=False)
    # SET NULL: these rows are the activity log AND the audit trail, so they
    # outlive the account. The row survives with its actor anonymized; the
    # `user.deleted` audit event records which username the id belonged to.
    user_id = Column(String, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    event_type = Column(String, nullable=False)
    details = Column(JSON, default=dict)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # The only reads of this table filter by organization and order by time
    # (the Logs tab, analytics, the export). A leading org_id also satisfies
    # the foreign-key case, so this stands in for a bare org_id index.
    __table_args__ = (
        Index("ix_usage_events_org_created", "org_id", "created_at"),
    )


ADMIN_ACTION_OUTCOMES = ("started", "completed", "failed")


class AdminAction(Base):
    """One run of the server-side admin command (`python -m app.admin`) that
    changes something: a first-install bootstrap or an account recovery.

    Written in two steps. The `started` row is committed before the command
    calls the sign-in provider, so a run that dies half way still leaves a
    trace of who started what and why; the same row is then marked
    `completed` (or `failed`) in the transaction that makes the change. The
    clinic's own record of a recovery is its `user.breakglass` audit row in
    `usage_events`; this table is the operator's record and is never shown
    in the app. It never holds a password, a token or a link.
    """
    __tablename__ = "admin_actions"
    id = Column(Integer, primary_key=True, autoincrement=True)
    # SET NULL: the record outlives an organization or account removed later.
    org_id = Column(String, ForeignKey("organizations.id", ondelete="SET NULL"), nullable=True, index=True)
    target_user_id = Column(String, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    # The username at the time, kept because the account may be renamed or removed.
    target_username = Column(String, nullable=False, default="")
    command = Column(String, nullable=False)
    action = Column(String, nullable=False)
    actor = Column(String, nullable=False)
    reason = Column(Text, nullable=False, default="")
    outcome = Column(String, nullable=False, default="started")
    # A short, fixed description of why a run failed. Never a provider's raw answer.
    failure = Column(String, nullable=True)
    started_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    finished_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "outcome IN (" + ", ".join(f"'{o}'" for o in ADMIN_ACTION_OUTCOMES) + ")",
            name="ck_admin_actions_outcome",
        ),
    )


class SavedFilter(Base):
    """User-saved filter combinations for quick reuse on the Search page (e.g.
    "Pediatrics, Medicaid accepted") -- per-account, so it follows the user
    across devices. Capped at
    MAX_SAVED_FILTERS per user in the router."""
    __tablename__ = "saved_filters"
    id = Column(Integer, primary_key=True, autoincrement=True)
    # CASCADE: presets are private to the person who saved them, same reasoning as PersonalNote.
    user_id = Column(String, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    name = Column(String, nullable=False)
    filters = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_saved_filter_user_name"),)


class Notification(Base):
    """Something that happened to this person's work while they were elsewhere.

    A change request is submitted and then decided by someone else, possibly
    days later. The submitter had no way to learn the outcome short of opening
    the queue and re-reading their own rows -- so an approval that silently
    corrected a value, or a rejection with a reason attached, reached nobody.

    Deliberately per-user rather than per-org: this is a personal inbox, not a
    second audit trail. The audit trail already records every decision (see
    audit.py) and is queried by administrators; this records only the ones a
    particular person needs told about, and is queried by that person alone.

    `payload` is free-form JSON because what identifies a change-request outcome
    is not what will identify a ticket reply. It is bounded as a whole in
    notifications.py, the same way change-request payloads and saved filters
    are bounded in schemas.py -- shape varies, size must not.

    `dismissed_at` rather than a boolean or a delete: "when did they clear it"
    survives as a fact, and dismissal on one device has to be visible from
    another. A row is never removed, so the same notification cannot come back
    on a second machine that had not seen it dismissed yet.
    """
    __tablename__ = "notifications"
    id = Column(Integer, primary_key=True, autoincrement=True)
    # CASCADE: a deleted account takes its inbox with it.
    user_id = Column(String, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    type = Column(String, nullable=False)
    payload = Column(JSON, nullable=False, default=dict)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    dismissed_at = Column(DateTime(timezone=True), nullable=True)

    # The only read this table gets: one user's undismissed rows, newest first.
    # Without the index that is a full scan on every poll, and the client polls
    # once a minute per signed-in session.
    __table_args__ = (
        Index("ix_notifications_user_dismissed", "user_id", "dismissed_at"),
    )


class TicketCategory(str, enum.Enum):
    """What kind of help someone is asking for.

    An allow-list rather than free text: the queue is triaged by category, and a
    field anyone can type into stops being a filter within a week.

    Adding a value here is the whole change -- `category` is a TEXT column
    validated in app/schemas.py, exactly as the note on SupportTicket predicted,
    so `feature_request` needed no migration and no deploy ordering.
    """
    bug = "bug"
    data_problem = "data_problem"
    access = "access"
    question = "question"
    feature_request = "feature_request"
    # A discrepancy reported against a prior-auth card: "this rule looks
    # wrong" about the reference data, not about the application. Shared like data_problem/question below --
    # the people who work the prior-auth catalog daily (Basic/Advanced) are
    # the ones who can tell whether the card is actually stale.
    prior_auth = "prior_auth"
    # A steward or Master asks for an insurer, a specialty or a town to be added to the standard
    # lists (POST /requests/addition, app/routers/addition_requests.py). Master-only by default (not shared); it is
    # also a LOCKED category, so it always lands in Master triage and is sent to ReferralFinderX in the same commit.
    addition = "addition"


# Which categories are a team concern rather than Master's alone.
#
# `data_problem` and `question` are about the directory's *content* -- a wrong
# fax number, "does this practice still take this plan" -- and the people who
# work that content daily are Basic and Advanced. Routing those through Master
# would make the one role that cannot be scaled the bottleneck on the two
# kinds of report that arrive most often.
#
# `bug`, `access` and `feature_request` stay Master-only: the first two are
# about the system and its accounts rather than the data, and the third is a
# roadmap question. None is a thing a colleague can act on, and all three tend
# to carry account or environment detail that has no reason to be org-readable.
SHARED_CATEGORIES = frozenset({
    TicketCategory.data_problem.value,
    TicketCategory.question.value,
    TicketCategory.prior_auth.value,
})

# Derived rather than listed, so a category added to the enum above is
# Master-only until somebody deliberately widens it. The fail-closed direction
# is the one worth defaulting to: a new category quietly becoming org-readable
# is a disclosure, while a new category quietly staying private is an
# inconvenience somebody reports.
MASTER_ONLY_CATEGORIES = frozenset(c.value for c in TicketCategory) - SHARED_CATEGORIES


class TicketStatus(str, enum.Enum):
    open = "open"
    in_progress = "in_progress"
    resolved = "resolved"


class SupportTicket(Base):
    """A request for help from someone using the directory.

    Open to every role including Lite, which is the point: Lite exists so a
    person at a desk can be given the directory without the back-office
    workflow, and "I can't find X" is exactly the report that would otherwise
    never reach anyone. Nothing here feeds the change-request queue -- a ticket
    is a conversation, not a proposed edit.

    `category` and `status` are plain string columns holding the values of the
    two enums above, matching ChangeRequest.status rather than Office.pedi. A
    native Postgres enum would make every future value a schema migration and a
    deploy-ordering problem; the allow-list is enforced in app/schemas.py, which
    is where every other client-writable constraint in this application lives.

    `org_id` is copied from the submitter's own row at creation and never taken
    from the request, so a ticket cannot be filed into another organization's
    queue.
    """
    __tablename__ = "support_tickets"
    id = Column(String, primary_key=True, default=_uuid)
    org_id = Column(String, ForeignKey("organizations.id"), nullable=False)
    # Nullable because the ticket outlives its submitter: it is an org record of
    # a problem reported and how it was answered, not the submitter's private
    # data. Deleting the account nulls this; `submitted_by_name` below keeps the
    # thread readable.
    user_id = Column(String, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # Null while the account exists -- the display name is resolved live so a
    # rename shows in old tickets. Written once by delete_user, the moment the
    # live source is about to disappear.
    submitted_by_name = Column(String, nullable=True)
    category = Column(String, nullable=False)
    subject = Column(String, nullable=False)
    status = Column(String, nullable=False, default=TicketStatus.open.value, server_default="open")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # Moves on a reply or a status change, which is what orders the Master
    # queue: the ticket someone just added to is the one that needs attention,
    # not the one that happens to be oldest.
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # Flagged for Master review by a Basic or Advanced reviewer working the
    # shared queue. A marker, not a lock: everyone who could work the ticket
    # before still can, and the only thing that changes is that it is now
    # impossible to miss in the Master queue.
    #
    # Nullable timestamp rather than a boolean, for the same reason
    # `dismissed_at` is one on Notification: "when" answers "whether" as well,
    # and a boolean would need a second column to say how long a flag has
    # been sitting there.
    escalated_at = Column(DateTime(timezone=True), nullable=True)
    # Named, with ON DELETE SET NULL, so escalating, then deleting the
    # escalator, never raises an IntegrityError.
    escalated_by_id = Column(
        String, ForeignKey("users.id", name="fk_support_tickets_escalated_by_id", ondelete="SET NULL"),
        nullable=True, index=True)

    # The partial index on (org_id, escalated_at) WHERE escalated_at IS NOT
    # NULL is Postgres-only (app/pg_checks.py).
    __table_args__ = (
        Index("ix_support_tickets_org_status", "org_id", "status"),
        Index("ix_support_tickets_user", "user_id"),
    )

    messages = relationship(
        "TicketMessage", cascade="all, delete-orphan",
        primaryjoin="SupportTicket.id == TicketMessage.ticket_id",
        order_by="TicketMessage.created_at",
    )


class TicketMessage(Base):
    """One message in a ticket's thread, from the submitter or from a Master.

    The opening description is a message like any other rather than a column on
    the ticket, so the first thing said and everything said afterwards render
    through one code path and neither can gain formatting the other lacks.
    """
    __tablename__ = "ticket_messages"
    id = Column(Integer, primary_key=True, autoincrement=True)
    ticket_id = Column(String, ForeignKey("support_tickets.id", ondelete="CASCADE"), nullable=False)
    # Same shape as SupportTicket.user_id / submitted_by_name: the thread is an
    # org record, so a deleted author nulls the id and the name written at
    # deletion time keeps who-said-what readable.
    author_id = Column(String, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    __table_args__ = (Index("ix_ticket_messages_ticket", "ticket_id"),)
    author_name = Column(String, nullable=True)
    body = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class Snapshot(Base):
    """Point-in-time full org data dump for History/Undo. Auto-created before
    destructive catalog operations (specialty/subspecialty rename/delete/merge,
    insurance plan removal, location removal); retained SNAPSHOT_RETENTION_DAYS."""
    __tablename__ = "snapshots"
    id = Column(String, primary_key=True, default=_uuid)
    org_id = Column(String, ForeignKey("organizations.id"), nullable=False, index=True)
    action = Column(String, nullable=False)
    description = Column(String, default="")
    created_by = Column(String, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    payload = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


# ---------------------------------------------------------------------------
# The directory shape: group, practice option, facility, provider and license,
# affiliation, tag and contact line. The Postgres baseline builds the same
# tables under the same table, column, constraint and index names. Every link
# carries org_id in a composite key, so a row can only point at rows of its
# own organization, and every foreign key -- single or composite -- leads an
# index with the same columns in order (tests/test_fk_indexes.py).
#
# Checks: the Postgres-only ones (URL, NPI, state and ZIP patterns, trimmed
# names, jsonb types) stay in the migration, like ck_offices_website_url;
# every other check is declared here under the migration's name, so SQLite
# enforces it in the suite as well.
#
# The catalog links -- a practice's or provider's specialty, a facility's
# town, a tag's subspecialty, a contact line's tag -- are ON DELETE SET NULL
# (col) in Postgres. They carry no ondelete
# here: SQLite cannot parse the column list, and a plain SET NULL would null
# org_id with it. The catalog routes (app/routers/specialties.py) clear or
# re-point the specialty and subspecialty links themselves before deleting a
# catalog row; nothing deletes a town or a tag yet.
# ---------------------------------------------------------------------------

# Where a directory fact may come from: an official site, a health system, a
# government source, the organization's own social page, a news post, or a
# business record in force now, each under its own rule in the data engine.
# Rating and booking sites are not a class: they stay refused.
SOURCE_CLASSES = (
    "official-site", "health-system", "government", "org-social", "news", "business-record",
)
# What kind of page a citation is. The data engine's apply and drop rules turn on it:
# a contact form or one clinician's biography is never an office's website.
PAGE_KINDS = (
    "", "location", "locations_list", "system_directory", "provider_bio", "homepage",
    "contact_form", "social", "news", "business_record", "registry",
)
TAG_TYPES = ("subspecialty", "procedure", "condition", "test", "service")
LICENSE_STATUSES = ("", "active", "inactive")
# What one directory_audit row can be about.
AUDIT_ENTITIES = (
    "group", "practice", "facility", "provider", "office", "office_provider", "affiliation",
    "provider_tag", "office_tag", "facility_tag", "practice_tag", "group_tag", "contact_line", "license",
    "intake",
)
AUDIT_OUTCOMES = ("apply", "exception", "drop")


def _lineage_columns():
    """The stamp, copy lineage and touch record every directory entity carries.

    `verified_at` is the stamp: set when a pass was accurate enough to stand in
    the directory (applied by the data engine from trusted sources, or
    checked by a person). `core_source_id` names the core row a tenant copy came from --
    deliberately not a foreign key, since a tenant row may never hold a key into
    another organization. `touched_at` / `touched_fields` record the tenant's
    first human edit and each field edited; a touched field belongs to the
    tenant and the core never writes over it.
    """
    return dict(
        verified_at=Column(DateTime(timezone=True), nullable=True),
        core_source_id=Column(Integer, nullable=True),
        touched_at=Column(DateTime(timezone=True), nullable=True),
        touched_fields=Column(_JSONB, nullable=False, default=dict, server_default=text("'{}'")),
        created_at=Column(DateTime(timezone=True), nullable=False, server_default=func.now()),
        updated_at=Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()),
    )


def _source_class_check(table: str) -> CheckConstraint:
    """ck_<table>_source_class: blank, or one of the allowed source classes."""
    return CheckConstraint(
        f"source_class = '' OR source_class IN ({_in(SOURCE_CLASSES)})", name=f"ck_{table}_source_class")


class DirectoryGroup(Base):
    """The advertised organization: a health system or an independent
    practice under its own advertised name. A site or a program is never a group."""
    __tablename__ = "directory_groups"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id", name="fk_directory_groups_org_id"), nullable=False)
    # The advertised name. Not unique: two unrelated independents may advertise
    # the same one. The state business record is what identifies an
    # organization (uq_directory_groups_org_business_record).
    name = Column(String, nullable=False)
    # The registered name, for matching the state business record. Never shown
    # and never searched.
    legal_name = Column(String, nullable=False, default="")
    kind = Column(String, nullable=False, default="independent")
    website = Column(String, nullable=False, default="")
    # The organization's own NPI (a type 2, organization NPI), when the public file matches.
    npi = Column(String, nullable=False, default="")
    # The state business-registry record, the third
    # input of a state pack alongside the license list and the system names.
    business_record_id = Column(String, nullable=False, default="")
    business_record_state = Column(String, nullable=False, default="")
    locals().update(_lineage_columns())

    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_directory_groups_org_id_id"),
        CheckConstraint("kind IN ('health_system', 'independent')", name="ck_directory_groups_kind"),
        Index("ix_directory_groups_org_name", "org_id", func.lower(text("name"))),
        Index("uq_directory_groups_org_business_record", "org_id", "business_record_state", "business_record_id",
              unique=True, postgresql_where=text("business_record_id <> ''"),
              sqlite_where=text("business_record_id <> ''")),
        _core_source_index("directory_groups"),
    )


class GroupAlias(Base):
    """A former or alternative name of a group, with the date and the page, so
    a rename (a health system taking a new name, say) is a tracked
    fact and a search on the old name still lands."""
    __tablename__ = "group_aliases"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id", name="fk_group_aliases_org_id"), nullable=False)
    group_id = Column(Integer, nullable=False)
    alias = Column(String, nullable=False)
    kind = Column(String, nullable=False, default="former_name")
    in_use_until = Column(Date, nullable=True)
    source_url = Column(String, nullable=False, default="")
    noted_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "group_id"], ["directory_groups.org_id", "directory_groups.id"],
            name="fk_group_aliases_group_id", ondelete="CASCADE"),
        CheckConstraint("kind IN ('former_name', 'also_known_as')", name="ck_group_aliases_kind"),
        Index("uq_group_aliases_org_group_alias", "org_id", "group_id", func.lower(text("alias")), unique=True),
    )


# The kinds an office alias may be: its own list, not a copy of
# ck_group_aliases_kind -- 'clinic_name' is the name a clinic used for an
# office before the core directory's name superseded it.
OFFICE_ALIAS_KINDS = ("former_name", "also_known_as", "clinic_name")


class OfficeAlias(Base):
    """A former or other name of an office, so a search on the old name
    still lands and the card can say "Formerly X". Written only by the core
    merge tool; no route writes it. The `GroupAlias`
    shape, with the office's composite key."""
    __tablename__ = "office_aliases"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id", name="fk_office_aliases_org_id"), nullable=False)
    office_id = Column(Integer, nullable=False)
    alias = Column(String, nullable=False)
    kind = Column(String, nullable=False, default="former_name", server_default=text("'former_name'"))
    noted_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    source = Column(String, nullable=False, default="", server_default=text("''"))

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "office_id"], ["offices.org_id", "offices.id"],
            name="fk_office_aliases_office_id", ondelete="CASCADE"),
        UniqueConstraint("org_id", "id", name="uq_office_aliases_org_id_id"),
        # The alias's own shape (trimmed, not blank) is a Postgres-only check
        # (app/pg_checks.py): SQLite has no btrim.
        CheckConstraint(f"kind IN ({_in(OFFICE_ALIAS_KINDS)})", name="ck_office_aliases_kind"),
        Index("uq_office_aliases_org_office_alias", "org_id", "office_id", func.lower(text("alias")), unique=True),
    )


class Practice(Base):
    """The specialty-practice option under a group -- "Example Health
    Cardiovascular Institute". Every office under that name stays in this one
    option."""
    __tablename__ = "practices"
    # on the table, never named by the ORM (see main_phone).
    __mapper_args__ = {"exclude_properties": ["main_phone"]}
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id", name="fk_practices_org_id"), nullable=False)
    group_id = Column(Integer, nullable=False)
    specialty_id = Column(Integer, nullable=True)
    name = Column(String, nullable=False)
    website = Column(String, nullable=False, default="")
    # the practice's main line, from its own site; each office
    # keeps its own phone. On the table, not mapped, like the office's coverage.
    main_phone = Column(String, nullable=False, server_default="")
    locals().update(_lineage_columns())

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "group_id"], ["directory_groups.org_id", "directory_groups.id"],
            name="fk_practices_group_id"),
        CheckConstraint(f"length(main_phone) <= {MAX_MAIN_PHONE}", name="ck_practices_main_phone"),
        # ON DELETE SET NULL (specialty_id) in Postgres -- see the section note.
        ForeignKeyConstraint(
            ["org_id", "specialty_id"], ["specialties.org_id", "specialties.id"],
            name="fk_practices_specialty_id"),
        UniqueConstraint("org_id", "id", name="uq_practices_org_id_id"),
        UniqueConstraint("org_id", "group_id", "id", name="uq_practices_org_group_id"),
        Index("ix_practices_org_specialty", "org_id", "specialty_id"),
        Index("uq_practices_org_group_name", "org_id", "group_id", func.lower(text("name")), unique=True),
        _core_source_index("practices"),
    )


class Facility(Base):
    """A place -- a site or a hospital -- owned by one group. Offices are the
    practice options working there; phone and fax stay on the office."""
    __tablename__ = "facilities"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id", name="fk_facilities_org_id"), nullable=False)
    group_id = Column(Integer, nullable=False)
    name = Column(String, nullable=False, default="")
    kind = Column(String, nullable=False, default="site")
    address_line = Column(String, nullable=False, default="")
    town_id = Column(Integer, nullable=True)
    state = Column(String, nullable=False, default="")
    postal_code = Column(String, nullable=False, default="")
    # The page for this location -- never one clinician's biography, never a
    # contact form (the data engine's source rules).
    website = Column(String, nullable=False, default="")
    npi = Column(String, nullable=False, default="")
    locals().update(_lineage_columns())

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "group_id"], ["directory_groups.org_id", "directory_groups.id"],
            name="fk_facilities_group_id"),
        # ON DELETE SET NULL (town_id) in Postgres -- see the section note.
        ForeignKeyConstraint(
            ["org_id", "town_id"], ["towns.org_id", "towns.id"], name="fk_facilities_town_id"),
        UniqueConstraint("org_id", "id", name="uq_facilities_org_id_id"),
        UniqueConstraint("org_id", "group_id", "id", name="uq_facilities_org_group_id"),
        CheckConstraint("name <> '' OR address_line <> ''", name="ck_facilities_named_or_addressed"),
        CheckConstraint("kind IN ('site', 'hospital')", name="ck_facilities_kind"),
        Index("ix_facilities_org_town", "org_id", "town_id"),
        _core_source_index("facilities"),
    )


class Provider(Base):
    """A person who sees patients. `npi` is the government ID from the NPPES
    file, stored only when that file matched this person, with the date it
    did (ck_providers_npi_matched). State licenses are rows of their own
    (ProviderLicense)."""
    __tablename__ = "providers"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id", name="fk_providers_org_id"), nullable=False)
    full_name = Column(String, nullable=False)
    first_name = Column(String, nullable=False, default="")
    last_name = Column(String, nullable=False, default="")
    credentials = Column(String, nullable=False, default="")
    specialty_id = Column(Integer, nullable=True)
    npi = Column(String, nullable=False, default="")
    npi_matched_at = Column(DateTime(timezone=True), nullable=True)
    npi_source = Column(String, nullable=False, default="")
    # Their biography on the organization's own site: an acceptable page for
    # this person when it also prints the site's address and phone.
    bio_url = Column(String, nullable=False, default="")
    locals().update(_lineage_columns())

    __table_args__ = (
        # ON DELETE SET NULL (specialty_id) in Postgres -- see the section note.
        ForeignKeyConstraint(
            ["org_id", "specialty_id"], ["specialties.org_id", "specialties.id"],
            name="fk_providers_specialty_id"),
        UniqueConstraint("org_id", "id", name="uq_providers_org_id_id"),
        CheckConstraint("npi = '' OR npi_matched_at IS NOT NULL", name="ck_providers_npi_matched"),
        Index("ix_providers_org_specialty", "org_id", "specialty_id"),
        Index("uq_providers_org_npi", "org_id", "npi", unique=True,
              postgresql_where=text("npi <> ''"), sqlite_where=text("npi <> ''")),
        _core_source_index("providers"),
    )


class ProviderLicense(Base):
    """One state license of a provider, with its status and the date it was
    checked. One row per state and number, so a person licensed in two states
    has two rows."""
    __tablename__ = "provider_licenses"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id", name="fk_provider_licenses_org_id"), nullable=False)
    provider_id = Column(Integer, nullable=False)
    state = Column(String, nullable=False)
    number = Column(String, nullable=False)
    status = Column(String, nullable=False, default="")
    checked_at = Column(DateTime(timezone=True), nullable=True)
    source_url = Column(String, nullable=False, default="")
    source_class = Column(String, nullable=False, default="")
    locals().update(_lineage_columns())

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "provider_id"], ["providers.org_id", "providers.id"],
            name="fk_provider_licenses_provider_id", ondelete="CASCADE"),
        CheckConstraint(f"status IN ({_in(LICENSE_STATUSES)})", name="ck_provider_licenses_status"),
        _source_class_check("provider_licenses"),
        Index("uq_provider_licenses_identity", "org_id", "provider_id", "state", "number", unique=True),
        _core_source_index("provider_licenses"),
    )


class OfficeProvider(Base):
    """Who practices at which office (a practice option at a place)."""
    __tablename__ = "office_providers"
    org_id = Column(String, ForeignKey("organizations.id", name="fk_office_providers_org_id"), primary_key=True)
    office_id = Column(Integer, primary_key=True)
    provider_id = Column(Integer, primary_key=True)
    source_url = Column(String, nullable=False, default="")
    source_class = Column(String, nullable=False, default="")
    retrieved_at = Column(DateTime(timezone=True), nullable=True)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "office_id"], ["offices.org_id", "offices.id"],
            name="fk_office_providers_office_id", ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["org_id", "provider_id"], ["providers.org_id", "providers.id"],
            name="fk_office_providers_provider_id", ondelete="CASCADE"),
        _source_class_check("office_providers"),
        Index("ix_office_providers_org_provider", "org_id", "provider_id"),
    )


class ProviderAffiliation(Base):
    """A confirmed affiliation, held on the provider: membership of a health
    system, or privileges at a hospital. Linked to the group or the hospital
    facility when the directory has it; otherwise named as printed."""
    __tablename__ = "provider_affiliations"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id", name="fk_provider_affiliations_org_id"), nullable=False)
    provider_id = Column(Integer, nullable=False)
    kind = Column(String, nullable=False)
    group_id = Column(Integer, nullable=True)
    facility_id = Column(Integer, nullable=True)
    name = Column(String, nullable=False, default="")
    source_url = Column(String, nullable=False, default="")
    source_class = Column(String, nullable=False, default="")
    retrieved_at = Column(DateTime(timezone=True), nullable=True)
    locals().update(_lineage_columns())

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "provider_id"], ["providers.org_id", "providers.id"],
            name="fk_provider_affiliations_provider_id", ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["org_id", "group_id"], ["directory_groups.org_id", "directory_groups.id"],
            name="fk_provider_affiliations_group_id"),
        ForeignKeyConstraint(
            ["org_id", "facility_id"], ["facilities.org_id", "facilities.id"],
            name="fk_provider_affiliations_facility_id"),
        CheckConstraint("kind IN ('health_system', 'hospital_privileges')", name="ck_provider_affiliations_kind"),
        CheckConstraint(
            "(kind = 'health_system' AND facility_id IS NULL AND (group_id IS NOT NULL OR name <> '')) "
            "OR (kind = 'hospital_privileges' AND group_id IS NULL AND (facility_id IS NOT NULL OR name <> ''))",
            name="ck_provider_affiliations_target"),
        _source_class_check("provider_affiliations"),
        Index("uq_provider_affiliations_identity", "org_id", "provider_id", "kind",
              func.coalesce(text("group_id"), 0), func.coalesce(text("facility_id"), 0),
              func.lower(text("name")), unique=True),
        Index("ix_provider_affiliations_org_group", "org_id", "group_id"),
        Index("ix_provider_affiliations_org_facility", "org_id", "facility_id"),
        _core_source_index("provider_affiliations"),
    )


class Tag(Base):
    """A typed tag: subspecialty, procedure, condition (treated), test or
    service. A subspecialty tag may point at the existing subspecialty catalog
    row of the same name, so there is one vocabulary, not two."""
    __tablename__ = "tags"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id", name="fk_tags_org_id"), nullable=False)
    tag_type = Column(String, nullable=False)
    name = Column(String, nullable=False)
    # The short form people also use, shown in parentheses and searched, e.g.
    # "Electrocardiogram (EKG)".
    abbreviation = Column(String, nullable=False, default="")
    subspecialty_id = Column(Integer, nullable=True)
    sort_order = Column(Integer, nullable=False, default=0)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    # the shared vocabulary key.
    vocab_key = Column(String, nullable=True)

    __table_args__ = (
        # ON DELETE SET NULL (subspecialty_id) in Postgres -- see the section note.
        ForeignKeyConstraint(
            ["org_id", "subspecialty_id"], ["subspecialties.org_id", "subspecialties.id"],
            name="fk_tags_subspecialty_id"),
        UniqueConstraint("org_id", "id", name="uq_tags_org_id_id"),
        CheckConstraint(f"tag_type IN ({_in(TAG_TYPES)})", name="ck_tags_tag_type"),
        CheckConstraint("subspecialty_id IS NULL OR tag_type = 'subspecialty'", name="ck_tags_subspecialty_link"),
        Index("ix_tags_org_subspecialty", "org_id", "subspecialty_id"),
        Index("uq_tags_org_type_name", "org_id", "tag_type", func.lower(text("name")), unique=True),
        Index("uq_tags_org_vocab_key", "org_id", "vocab_key", unique=True,
              postgresql_where=text("vocab_key IS NOT NULL"),
              sqlite_where=text("vocab_key IS NOT NULL")),
    )


class ProviderTag(Base):
    """A tag lives on the person wherever the page ties it to one -- that is
    the aim. Where the page ties it only to a
    layer above -- an office, a place, a practice or a group -- it lives there
    instead: OfficeTag, FacilityTag, PracticeTag, GroupTag. Every layer shows
    its own tags plus every tag stored below it (the inherited_*_tags views in
    Postgres, app code elsewhere), read at query time; no tag row is ever
    copied onto a parent."""
    __tablename__ = "provider_tags"
    org_id = Column(String, ForeignKey("organizations.id", name="fk_provider_tags_org_id"), primary_key=True)
    provider_id = Column(Integer, primary_key=True)
    tag_id = Column(Integer, primary_key=True)
    source_url = Column(String, nullable=False, default="")
    source_class = Column(String, nullable=False, default="")
    retrieved_at = Column(DateTime(timezone=True), nullable=True)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "provider_id"], ["providers.org_id", "providers.id"],
            name="fk_provider_tags_provider_id", ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["org_id", "tag_id"], ["tags.org_id", "tags.id"], name="fk_provider_tags_tag_id", ondelete="CASCADE"),
        _source_class_check("provider_tags"),
        Index("ix_provider_tags_org_tag", "org_id", "tag_id"),
    )


class OfficeTag(Base):
    """A tag the page ties to an office with no person named for it -- a
    program page, say (a tag lives on the person
    where possible, otherwise on the office, place, practice or group the page
    ties it to). This office's own fact, never a copy of a provider's tag; the
    inherited_*_tags views read it in (`levels`), never copy it upward."""
    __tablename__ = "office_tags"
    org_id = Column(String, ForeignKey("organizations.id", name="fk_office_tags_org_id"), primary_key=True)
    office_id = Column(Integer, primary_key=True)
    tag_id = Column(Integer, primary_key=True)
    source_url = Column(String, nullable=False, default="")
    source_class = Column(String, nullable=False, default="")
    retrieved_at = Column(DateTime(timezone=True), nullable=True)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "office_id"], ["offices.org_id", "offices.id"],
            name="fk_office_tags_office_id", ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["org_id", "tag_id"], ["tags.org_id", "tags.id"], name="fk_office_tags_tag_id", ondelete="CASCADE"),
        _source_class_check("office_tags"),
        Index("ix_office_tags_org_tag", "org_id", "tag_id"),
    )


class FacilityTag(Base):
    """A tag the page ties to a place with no person or office named for it --
    a service the whole site offers, say (a tag
    lives on the person where possible, otherwise on the office, place,
    practice or group the page ties it to). This facility's own fact, never a
    copy of a provider's or an office's tag; the inherited_*_tags views read it
    in (`levels`), never copy it upward or down."""
    __tablename__ = "facility_tags"
    org_id = Column(String, ForeignKey("organizations.id", name="fk_facility_tags_org_id"), primary_key=True)
    facility_id = Column(Integer, primary_key=True)
    tag_id = Column(Integer, primary_key=True)
    source_url = Column(String, nullable=False, default="")
    source_class = Column(String, nullable=False, default="")
    retrieved_at = Column(DateTime(timezone=True), nullable=True)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "facility_id"], ["facilities.org_id", "facilities.id"],
            name="fk_facility_tags_facility_id", ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["org_id", "tag_id"], ["tags.org_id", "tags.id"], name="fk_facility_tags_tag_id", ondelete="CASCADE"),
        _source_class_check("facility_tags"),
        Index("ix_facility_tags_org_tag", "org_id", "tag_id"),
    )


class PracticeTag(Base):
    """A tag the page ties to a practice option with no person or office named
    for it (a tag lives on the person where
    possible, otherwise on the office, place, practice or group the page ties
    it to). This practice's own fact, never a copy of a provider's or an
    office's tag; the inherited_*_tags views read it in (`levels`), never copy
    it upward or down."""
    __tablename__ = "practice_tags"
    org_id = Column(String, ForeignKey("organizations.id", name="fk_practice_tags_org_id"), primary_key=True)
    practice_id = Column(Integer, primary_key=True)
    tag_id = Column(Integer, primary_key=True)
    source_url = Column(String, nullable=False, default="")
    source_class = Column(String, nullable=False, default="")
    retrieved_at = Column(DateTime(timezone=True), nullable=True)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "practice_id"], ["practices.org_id", "practices.id"],
            name="fk_practice_tags_practice_id", ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["org_id", "tag_id"], ["tags.org_id", "tags.id"], name="fk_practice_tags_tag_id", ondelete="CASCADE"),
        _source_class_check("practice_tags"),
        Index("ix_practice_tags_org_tag", "org_id", "tag_id"),
    )


class GroupTag(Base):
    """A tag the page ties to a group with no person, office, place or
    practice named for it (a tag lives on the
    person where possible, otherwise on the layer the page ties it to). This
    group's own fact, never a copy of anything stored below it; the
    inherited_group_tags view reads it in (`levels`), never copies it down."""
    __tablename__ = "group_tags"
    org_id = Column(String, ForeignKey("organizations.id", name="fk_group_tags_org_id"), primary_key=True)
    group_id = Column(Integer, primary_key=True)
    tag_id = Column(Integer, primary_key=True)
    source_url = Column(String, nullable=False, default="")
    source_class = Column(String, nullable=False, default="")
    retrieved_at = Column(DateTime(timezone=True), nullable=True)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "group_id"], ["directory_groups.org_id", "directory_groups.id"],
            name="fk_group_tags_group_id", ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["org_id", "tag_id"], ["tags.org_id", "tags.id"], name="fk_group_tags_tag_id", ondelete="CASCADE"),
        _source_class_check("group_tags"),
        Index("ix_group_tags_org_tag", "org_id", "tag_id"),
    )


class ContactLine(Base):
    """A labeled phone or fax under exactly one office or one practice: a
    program's own line (a program stays a tag, never an office) or a
    practice-wide referral fax. `tag_id` names the program when there is one."""
    __tablename__ = "contact_lines"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id", name="fk_contact_lines_org_id"), nullable=False)
    office_id = Column(Integer, nullable=True)
    practice_id = Column(Integer, nullable=True)
    label = Column(String, nullable=False)
    phone = Column(String, nullable=False, default="")
    fax = Column(String, nullable=False, default="")
    tag_id = Column(Integer, nullable=True)
    source_url = Column(String, nullable=False, default="")
    source_class = Column(String, nullable=False, default="")
    retrieved_at = Column(DateTime(timezone=True), nullable=True)
    locals().update(_lineage_columns())

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "office_id"], ["offices.org_id", "offices.id"],
            name="fk_contact_lines_office_id", ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["org_id", "practice_id"], ["practices.org_id", "practices.id"],
            name="fk_contact_lines_practice_id", ondelete="CASCADE"),
        # ON DELETE SET NULL (tag_id) in Postgres -- see the section note.
        ForeignKeyConstraint(
            ["org_id", "tag_id"], ["tags.org_id", "tags.id"], name="fk_contact_lines_tag_id"),
        CheckConstraint("(office_id IS NULL) <> (practice_id IS NULL)", name="ck_contact_lines_one_subject"),
        CheckConstraint("phone <> '' OR fax <> ''", name="ck_contact_lines_has_number"),
        _source_class_check("contact_lines"),
        Index("ix_contact_lines_org_office", "org_id", "office_id"),
        Index("ix_contact_lines_org_practice", "org_id", "practice_id"),
        Index("ix_contact_lines_org_tag", "org_id", "tag_id"),
        Index("uq_contact_lines_identity", "org_id", func.coalesce(text("office_id"), 0),
              func.coalesce(text("practice_id"), 0), func.lower(text("label")), unique=True),
        _core_source_index("contact_lines"),
    )


class DirectorySource(Base):
    """One citation for one value on one directory row. More than one per field
    is allowed, so "two allowed sources agree" can be recorded as two rows."""
    __tablename__ = "directory_sources"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id", name="fk_directory_sources_org_id"), nullable=False)
    group_id = Column(Integer, nullable=True)
    practice_id = Column(Integer, nullable=True)
    facility_id = Column(Integer, nullable=True)
    provider_id = Column(Integer, nullable=True)
    office_id = Column(Integer, nullable=True)
    field = Column(String, nullable=False)
    value = Column(Text, nullable=False, default="")
    source_url = Column(String, nullable=False)
    source_title = Column(String, nullable=False, default="")
    source_class = Column(String, nullable=False)
    # What kind of page it is (PAGE_KINDS): a contact form or one clinician's
    # biography is never an office's website.
    page_kind = Column(String, nullable=False, default="")
    # What on the page tied the value to this row rather than a sibling.
    matched_on = Column(Text, nullable=False, default="")
    # The page's own date, where it has one: a news post, a business record.
    published_on = Column(Date, nullable=True)
    retrieved_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    recorded_by = Column(String, nullable=False, default="")

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "group_id"], ["directory_groups.org_id", "directory_groups.id"],
            name="fk_directory_sources_group_id", ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["org_id", "practice_id"], ["practices.org_id", "practices.id"],
            name="fk_directory_sources_practice_id", ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["org_id", "facility_id"], ["facilities.org_id", "facilities.id"],
            name="fk_directory_sources_facility_id", ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["org_id", "provider_id"], ["providers.org_id", "providers.id"],
            name="fk_directory_sources_provider_id", ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["org_id", "office_id"], ["offices.org_id", "offices.id"],
            name="fk_directory_sources_office_id", ondelete="CASCADE"),
        CheckConstraint(
            "(CASE WHEN group_id IS NULL THEN 0 ELSE 1 END)"
            " + (CASE WHEN practice_id IS NULL THEN 0 ELSE 1 END)"
            " + (CASE WHEN facility_id IS NULL THEN 0 ELSE 1 END)"
            " + (CASE WHEN provider_id IS NULL THEN 0 ELSE 1 END)"
            " + (CASE WHEN office_id IS NULL THEN 0 ELSE 1 END) = 1",
            name="ck_directory_sources_one_subject"),
        CheckConstraint(f"source_class IN ({_in(SOURCE_CLASSES)})", name="ck_directory_sources_class"),
        CheckConstraint(f"page_kind IN ({_in(PAGE_KINDS)})", name="ck_directory_sources_page_kind"),
        Index("ix_directory_sources_org_group", "org_id", "group_id"),
        Index("ix_directory_sources_org_practice", "org_id", "practice_id"),
        Index("ix_directory_sources_org_facility", "org_id", "facility_id"),
        Index("ix_directory_sources_org_provider", "org_id", "provider_id"),
        Index("ix_directory_sources_org_office", "org_id", "office_id"),
    )


class DirectoryAuditRow(Base):
    """One row per field per pass: the row it concerns, the old and new value,
    every source with its date, and the outcome -- apply, exception or drop.
    Keeps no foreign key to the row it describes, so the record outlives it.
    An exception carries its resolution once someone has decided it."""
    __tablename__ = "directory_audit"
    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id", name="fk_directory_audit_org_id"), nullable=False)
    run_id = Column(String, nullable=False, default="", index=True)
    entity = Column(String, nullable=False)
    entity_id = Column(Integer, nullable=True)
    entity_label = Column(String, nullable=False, default="")
    field = Column(String, nullable=False, default="")
    old_value = Column(Text, nullable=False, default="")
    new_value = Column(Text, nullable=False, default="")
    sources = Column(_JSONB, nullable=False, default=list, server_default=text("'[]'"))
    outcome = Column(String, nullable=False)
    reason = Column(Text, nullable=False, default="")
    resolution = Column(String, nullable=False, default="")
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    resolved_by = Column(String, nullable=False, default="")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        Index("ix_directory_audit_org_created", "org_id", "created_at"),
        Index("ix_directory_audit_open_exceptions", "org_id", "created_at",
              postgresql_where=text("outcome = 'exception' AND resolution = ''"),
              sqlite_where=text("outcome = 'exception' AND resolution = ''")),
        CheckConstraint(f"entity IN ({_in(AUDIT_ENTITIES)})", name="ck_directory_audit_entity"),
        CheckConstraint(f"outcome IN ({_in(AUDIT_OUTCOMES)})", name="ck_directory_audit_outcome"),
        CheckConstraint(
            "resolution IN ('', 'accepted', 'rejected') AND (resolution = '' OR outcome = 'exception')",
            name="ck_directory_audit_resolution"),
        CheckConstraint("(resolution = '') = (resolved_at IS NULL)", name="ck_directory_audit_resolved_at"),
    )


class CoreMatch(Base):
    """The clinic-to-core crosswalk, ids only, inside the clinic's own
    organization. Never routed, never copied; written only by the core merge
    tool."""
    __tablename__ = "core_matches"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id", name="fk_core_matches_org_id"),
                    nullable=False)
    level = Column(String, nullable=False)
    row_id = Column(Integer, nullable=False)
    core_row_id = Column(Integer, nullable=True)
    method = Column(String, nullable=False, default="", server_default="")
    confidence = Column(String, nullable=False)
    status = Column(String, nullable=False)
    matched_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    decided_at = Column(DateTime(timezone=True), nullable=True)
    decided_by = Column(String, nullable=False, default="", server_default="")

    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_core_matches_org_id_id"),
        CheckConstraint("level IN ('office', 'provider')", name="ck_core_matches_level"),
        CheckConstraint("confidence IN ('high', 'ambiguous', 'none')",
                        name="ck_core_matches_confidence"),
        CheckConstraint("status IN ('proposed', 'ambiguous', 'unmatched', 'applied', 'rejected')",
                        name="ck_core_matches_status"),
        Index("uq_core_matches_live_row", "org_id", "level", "row_id", unique=True,
              postgresql_where=text("status IN ('proposed', 'applied')"),
              sqlite_where=text("status IN ('proposed', 'applied')")),
        Index("uq_core_matches_live_core", "org_id", "level", "core_row_id", unique=True,
              postgresql_where=text("status IN ('proposed', 'applied')"),
              sqlite_where=text("status IN ('proposed', 'applied')")),
    )


# ---------------------------------------------------------------------------
# Ages and nudges. The office and the person are the only two subjects an age
# range may belong to. Nudges are a general building block, first used for a
# clinic's ages. The Postgres baseline builds these tables under the same
# names and bodies.
# ---------------------------------------------------------------------------


class AgeRange(Base):
    """The ages a subject -- an office or a person -- sees, stored in whole
    months as a half-open interval `[min_age_months, under_age_months)`.
    `under_age_months` NULL means no upper limit ("and up"). A row with no
    `tag_id` is office-wide; the office's untagged rows, together, are its
    complete answer. A row with a `tag_id` is a positive claim about that one
    program only, and never switches off the office-wide answer.

    `origin` marks a row the ages seed wrote from a clinic's own notes
    (`clinic_notes`) or its legacy Pedi mark (`clinic_pedi_mark`); every other
    row -- entered by a person, or read off a cited page -- carries ''.
    `ck_age_ranges_origin` keeps a seeded row an uncited, office-wide office
    row, so it can never pass for a cited core fact or a program row.

    `fk_age_ranges_tag_id` declares no `ondelete`: the database refuses to
    delete a tag a range still names (NO ACTION, not CASCADE), one of the
    guards that keep a program row from ever becoming an office-wide one."""
    __tablename__ = "age_ranges"
    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(String, ForeignKey("organizations.id", name="fk_age_ranges_org_id"), nullable=False)
    office_id = Column(Integer, nullable=True)
    provider_id = Column(Integer, nullable=True)
    min_age_months = Column(Integer, nullable=False, default=0)
    under_age_months = Column(Integer, nullable=True)
    # The program this range belongs to, when the page names one -- never a
    # foreign key that cascades: see fk_age_ranges_tag_id below.
    tag_id = Column(Integer, nullable=True)
    source_url = Column(String, nullable=False, default="")
    source_class = Column(String, nullable=False, default="")
    # '' or the clinic record a seed read it from.
    origin = Column(String, nullable=False, default="")
    retrieved_at = Column(DateTime(timezone=True), nullable=True)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "office_id"], ["offices.org_id", "offices.id"],
            name="fk_age_ranges_office_id", ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["org_id", "provider_id"], ["providers.org_id", "providers.id"],
            name="fk_age_ranges_provider_id", ondelete="CASCADE"),
        # NO ACTION on purpose (no ondelete): a tag a range names cannot be deleted.
        ForeignKeyConstraint(
            ["org_id", "tag_id"], ["tags.org_id", "tags.id"], name="fk_age_ranges_tag_id"),
        CheckConstraint("(office_id IS NULL) <> (provider_id IS NULL)", name="ck_age_ranges_one_subject"),
        CheckConstraint("min_age_months >= 0 AND min_age_months < 1440", name="ck_age_ranges_min"),
        CheckConstraint(
            "under_age_months IS NULL OR (under_age_months > min_age_months AND under_age_months < 1440)",
            name="ck_age_ranges_under"),
        CheckConstraint(
            "(min_age_months < 24 OR min_age_months % 12 = 0) AND "
            "(under_age_months IS NULL OR under_age_months <= 24 OR under_age_months % 12 = 0)",
            name="ck_age_ranges_whole_years"),
        _source_class_check("age_ranges"),
        CheckConstraint(
            "origin IN ('', 'clinic_notes', 'clinic_pedi_mark') AND "
            "(origin = '' OR (source_url = '' AND source_class = '' AND tag_id IS NULL "
            "AND office_id IS NOT NULL))",
            name="ck_age_ranges_origin"),
        Index("ix_age_ranges_org_office", "org_id", "office_id"),
        Index("ix_age_ranges_org_provider", "org_id", "provider_id"),
        Index("ix_age_ranges_org_tag", "org_id", "tag_id"),
        # One set's rows never share a lower bound: coalesce folds a NULL
        # subject/program key so two programs at the same age do not collide,
        # while replacing a set (delete-then-insert) never
        # meets this index against the row it is replacing.
        Index(
            "uq_age_ranges_identity", "org_id",
            func.coalesce(text("office_id"), 0), func.coalesce(text("provider_id"), 0),
            func.coalesce(text("tag_id"), 0), "min_age_months", unique=True,
        ),
    )


# Two viewonly relationships, assigned after both classes exist: `Base` is a
# classic `declarative_base()`, which accepts a relationship attached to an
# already-built class. "Reading upward": a
# person's range is a lead on their office, never copied onto it, so neither
# side cascades and neither is the object either class writes through.
#
# The join also binds `org_id`, not only the id
# column, so a reader of the relationship can never load another tenant's
# row even if one exists on disk (a forged row, or a future bug elsewhere
# that lets one in) -- the same tenant discipline every direct query in
# app/age_filter.py already applies by hand. Given as real column objects,
# not strings, since both classes already exist at this point in the module.
Office.age_ranges = relationship(
    "AgeRange", viewonly=True,
    primaryjoin=and_(Office.id == AgeRange.office_id, Office.org_id == AgeRange.org_id),
    foreign_keys=[AgeRange.office_id])
Provider.age_ranges = relationship(
    "AgeRange", viewonly=True,
    primaryjoin=and_(Provider.id == AgeRange.provider_id, Provider.org_id == AgeRange.org_id),
    foreign_keys=[AgeRange.provider_id])


# ---------------------------------------------------------------------------
# Teams and tickets. The Postgres baseline builds these five tables,
# `SupportTicket` and `TicketMessage`'s added columns, and the standalone
# `uq_users_org_id` index below under the same names and bodies.
# `ticket_events`' `actor_id`,
# `from_team_id`, `to_team_id` and `subject_user_id`, and
# `support_tickets.team_id`, carry no foreign key at all (enforced at the
# application layer).
#
# The standalone `uq_users_org_id` index below, declared outside
# `class User`, is the target every composite foreign key in this block
# points at.
# ---------------------------------------------------------------------------

TEAM_KINDS = ("team", "all_staff", "master_triage")
CEILINGS = ("lite", "staff", "steward")
TICKET_EVENT_TYPES = (
    "created", "routed", "taken", "assigned", "released", "moved", "sent_to_triage",
    "asked_raiser", "resolved", "reopened", "withdrawn", "raiser_gone", "category_changed",
    "sent_to_vendor", "vendor_withdrawn", "text_removed", "migrated",
    # The engine marks a sent request received (ticket_flow.engine_mark_received, actor system).
    "vendor_received",
)
VENDOR_STATUSES = ("sent", "received", "working", "need_detail", "fixed", "not_planned", "withdrawn")
# What an addition request asks for (vendor_requests.addition_kind; NULL on every other request).
ADDITION_KINDS = ("insurer", "specialty", "town")

# The split between a routed category (goes to a team through
# `ticket_routes`) and a locked one (always Master triage). These two are
# what the ticket flow reads. Defined here, ahead of
# `TicketRoute` below, since its check constraint names this tuple.
ROUTED_CATEGORIES = ("data_problem", "question", "prior_auth")
LOCKED_CATEGORIES = ("access", "bug", "feature_request", "addition")
assert set(ROUTED_CATEGORIES) | set(LOCKED_CATEGORIES) == {c.value for c in TicketCategory}


class Team(Base):
    """A named set of a clinic's people with a ceiling and, for a working
    team, a ticket queue. Three kinds of row: `team` (ordinary), `all_staff`
    (everyone in the clinic; at most one per clinic) and `master_triage` (exactly one per clinic, no
    ceiling, no member rows -- its workers are the clinic's enabled
    Masters, never `team_members` rows).

    `name` is never copied elsewhere: every screen resolves it by id when
    read, so the patient-information sweep (app/phi_sweep.py) can clear it
    (to `''`, shown as "Unnamed team (name removed)") with no copy left
    behind anywhere. Teams are archived, never deleted; `ck_teams_triage_never_archived` keeps the
    triage row exempt from even that."""
    __tablename__ = "teams"
    id = Column(String, primary_key=True, default=_uuid)
    org_id = Column(String, ForeignKey("organizations.id"), nullable=False)
    kind = Column(String, nullable=False)
    name = Column(String, nullable=False, default="", server_default="")
    description = Column(String, nullable=False, default="", server_default="")
    ceiling = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_by_id = Column(String, ForeignKey("users.id"), nullable=True)
    archived_at = Column(DateTime(timezone=True), nullable=True)
    # Set by every write to the team, its members, its leads and its routes,
    # under the team's row lock.
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("org_id", "id", name="uq_teams_org_id"),
        UniqueConstraint("org_id", "id", "kind", name="uq_teams_org_id_kind"),
        CheckConstraint(f"kind IN ({_in(TEAM_KINDS)})", name="ck_teams_kind"),
        CheckConstraint(
            "(kind = 'master_triage' AND ceiling IS NULL) OR "
            f"(kind IN ('team', 'all_staff') AND ceiling IN ({_in(CEILINGS)}))",
            name="ck_teams_ceiling"),
        CheckConstraint("kind <> 'master_triage' OR archived_at IS NULL", name="ck_teams_triage_never_archived"),
        CheckConstraint("length(name) <= 60", name="ck_teams_name_length"),
        CheckConstraint("length(description) <= 200", name="ck_teams_description_length"),
        Index("uq_teams_one_triage", "org_id", unique=True,
              postgresql_where=text("kind = 'master_triage'"), sqlite_where=text("kind = 'master_triage'")),
        Index("uq_teams_one_all_staff", "org_id", unique=True,
              postgresql_where=text("kind = 'all_staff'"), sqlite_where=text("kind = 'all_staff'")),
        Index("uq_teams_name", "org_id", func.lower(text("name")), unique=True,
              postgresql_where=text("archived_at IS NULL AND name <> ''"),
              sqlite_where=text("archived_at IS NULL AND name <> ''")),
        # House style (tests/test_fk_indexes.py, "every foreign key is
        # indexed, in the models and in the migration") needs a leading index
        # on every single-column foreign key.
        Index("ix_teams_created_by_id", "created_by_id"),
    )


class TeamMember(Base):
    """Who is on which team. The composite foreign key to
    `teams` names `team_kind` as well as `team_id`, so, together with
    `ck_team_members_kind` (which excludes `master_triage`), the database
    itself refuses a member row on the triage row, whatever wrote it: the
    database, not only the router, refuses.

    Neither composite foreign key below declares an `ondelete`, so both are
    NO ACTION, as the Postgres baseline builds them."""
    __tablename__ = "team_members"
    org_id = Column(String, nullable=False)
    team_id = Column(String, primary_key=True)
    user_id = Column(String, primary_key=True)
    team_kind = Column(String, nullable=False, default="team", server_default="team")
    is_lead = Column(Boolean, nullable=False, default=False, server_default="false")
    added_at = Column(DateTime(timezone=True), nullable=True)
    added_by_id = Column(String, ForeignKey("users.id"), nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "team_id", "team_kind"], ["teams.org_id", "teams.id", "teams.kind"],
            name="fk_team_members_team"),
        ForeignKeyConstraint(
            ["org_id", "user_id"], ["users.org_id", "users.id"], name="fk_team_members_user"),
        CheckConstraint("team_kind IN ('team', 'all_staff')", name="ck_team_members_kind"),
        Index("ix_team_members_user_id", "user_id"),
        # House style, as for teams.created_by_id above:
        # ix_team_members_user_id starts with user_id, not org_id, so it
        # does not lead either composite foreign key above; these three do.
        Index("ix_team_members_org_user", "org_id", "user_id"),
        Index("ix_team_members_org_team_kind", "org_id", "team_id", "team_kind"),
        Index("ix_team_members_added_by_id", "added_by_id"),
    )


class TicketRoute(Base):
    """Which team a routed category (`data_problem`, `question`,
    `prior_auth`) lands in. Only a routed category ever has a
    row here -- `access`, `bug` and `feature_request` are locked to Master
    triage in code, never in this table."""
    __tablename__ = "ticket_routes"
    org_id = Column(String, primary_key=True)
    category = Column(String, primary_key=True)
    team_id = Column(String, nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=True)
    updated_by_id = Column(String, nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(["org_id", "team_id"], ["teams.org_id", "teams.id"], name="fk_ticket_routes_team"),
        CheckConstraint(f"category IN ({_in(ROUTED_CATEGORIES)})", name="ck_ticket_routes_category"),
        # House-style gap (see teams.created_by_id above): the primary key
        # (org_id, category) does not lead fk_ticket_routes_team.
        Index("ix_ticket_routes_org_team", "org_id", "team_id"),
    )


class TicketEvent(Base):
    """The ticket's own append-only history, shown as gray
    lines to every reader of the ticket. Holds ids and allow-listed values
    only -- no free-text column and no copy of a team's or a person's name;
    a reader resolves `actor_id`/`subject_user_id` and
    `from_team_id`/`to_team_id` against the live `users`/`teams` rows,
    falling back to `actor_name`/`subject_user_name` only once
    `ticket_flow.before_person_delete` has frozen them for a deleted
    account."""
    __tablename__ = "ticket_events"
    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    org_id = Column(String, nullable=False)
    ticket_id = Column(String, nullable=False)
    type = Column(String, nullable=False)
    actor_kind = Column(String, nullable=False)
    actor_id = Column(String, nullable=True)
    from_team_id = Column(String, nullable=True)
    to_team_id = Column(String, nullable=True)
    subject_user_id = Column(String, nullable=True)
    actor_name = Column(String, nullable=True)
    subject_user_name = Column(String, nullable=True)
    from_value = Column(String, nullable=True)
    to_value = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "ticket_id"], ["support_tickets.org_id", "support_tickets.id"],
            name="fk_ticket_events_ticket"),
        CheckConstraint(f"type IN ({_in(TICKET_EVENT_TYPES)})", name="ck_ticket_events_type"),
        CheckConstraint("actor_kind IN ('person', 'system')", name="ck_ticket_events_actor_kind"),
        Index("ix_ticket_events_ticket", "ticket_id", "id"),
        # House-style gap (see teams.created_by_id above): ix_ticket_events_ticket
        # leads with ticket_id, not org_id, so it does not lead
        # fk_ticket_events_ticket's (org_id, ticket_id).
        Index("ix_ticket_events_org_ticket", "org_id", "ticket_id"),
    )


class VendorRequest(Base):
    """A ticket a Master sent outside the organization (the clinic-to-vendor channel), or an addition request
    (`addition_kind`)."""
    __tablename__ = "vendor_requests"
    id = Column(String, primary_key=True, default=_uuid)
    org_id = Column(String, nullable=False)
    ticket_id = Column(String, nullable=False)
    ticket_number = Column(Integer, nullable=False)
    category = Column(String, nullable=False)
    ticket_state = Column(String, nullable=False)
    sent_by_id = Column(String, nullable=True)
    sent_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    status = Column(String, nullable=False, default="sent", server_default="sent")
    owner_note = Column(String, nullable=False, default="", server_default="")
    answered_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    closed_at = Column(DateTime(timezone=True), nullable=True)
    masters_seen_at = Column(DateTime(timezone=True), nullable=True)
    raiser_seen_at = Column(DateTime(timezone=True), nullable=True)
    # The kind of an addition request; NULL otherwise.
    addition_kind = Column(String, nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "ticket_id"], ["support_tickets.org_id", "support_tickets.id"],
            name="fk_vendor_requests_ticket"),
        CheckConstraint(f"addition_kind IS NULL OR addition_kind IN ({_in(ADDITION_KINDS)})",
                        name="ck_vendor_requests_addition_kind"),
        CheckConstraint("ticket_state IN ('open', 'resolved')", name="ck_vendor_requests_state"),
        CheckConstraint(f"status IN ({_in(VENDOR_STATUSES)})", name="ck_vendor_requests_status"),
        CheckConstraint("length(owner_note) <= 280", name="ck_vendor_requests_owner_note_length"),
        Index("uq_vendor_requests_open_ticket", "ticket_id", unique=True,
              postgresql_where=text("closed_at IS NULL"), sqlite_where=text("closed_at IS NULL")),
        Index("ix_vendor_requests_closed_sent", "closed_at", "sent_at"),
        # Neither other index leads with org_id.
        Index("ix_vendor_requests_org_ticket", "org_id", "ticket_id"),
    )


# The standalone target every composite foreign key above points at, declared
# outside `class User` (see the header comment above).
Index("uq_users_org_id", User.org_id, User.id, unique=True)

# `support_tickets` and `ticket_messages` gain their team-and-ticket columns
# here, attached after their classes exist -- the same "Base is a classic
# declarative_base()" mechanism the age ranges use for a relationship, used
# here for plain columns instead.
SupportTicket.number = Column(Integer, nullable=True)
# No foreign key: a plain `team_id text` column -- the queue is enforced at the application
# layer.
SupportTicket.team_id = Column(String, nullable=True)
# SQLite (tests) keeps a plain FK, as the SQLite baseline does;
# Postgres 15's column-list `ON DELETE SET NULL (assignee_id)` on a composite
# foreign key has no portable SQLAlchemy form and stays in the migration.
SupportTicket.assignee_id = Column(String, ForeignKey("users.id"), nullable=True)
SupportTicket.about_kind = Column(String, nullable=True)
SupportTicket.about_id = Column(String, nullable=True)
SupportTicket.about_version = Column(Integer, nullable=True)
SupportTicket.context_route = Column(String, nullable=False, default="", server_default="")
SupportTicket.resolved_at = Column(DateTime(timezone=True), nullable=True)
# The technical details note a new ticket carries,
# cleaned by app/ticket_tech.py `clean`; null when the form sent none.
SupportTicket.tech_details = Column(_JSONB, nullable=True)

# The composite-key target ticket_events and vendor_requests point at above,
# plus the migration's other support_tickets indexes -- attached the same
# way as the columns just above, since they exist only once those columns do.
Index("uq_support_tickets_org_id", SupportTicket.org_id, SupportTicket.id, unique=True)
Index("uq_support_tickets_org_number", SupportTicket.org_id, SupportTicket.number, unique=True,
      postgresql_where=text("number IS NOT NULL"), sqlite_where=text("number IS NOT NULL"))
Index("ix_support_tickets_org_team_status", SupportTicket.org_id, SupportTicket.team_id, SupportTicket.status)
Index("ix_support_tickets_assignee", SupportTicket.assignee_id)

# ck_ticket_messages_kind is a Postgres-only check (app/pg_checks.py); SQLite
# enforces `kind` at the application layer only.
TicketMessage.kind = Column(String, nullable=False, default="reply", server_default="reply")


# Checks and an index PostgreSQL builds and SQLite cannot (app/pg_checks.py).
from . import pg_checks as _pg_checks  # noqa: E402

_pg_checks.attach(Base.metadata)
