"""The `DirectorySource` interface, the plain records that cross it, and `NullSource`.

A directory source is whatever a deployment plugs in to feed organizations' directories from a shared set of
office records: a folder of files (`FileSource`), or a service of the deployment's own. The API never depends on
one being there: the default, `NullSource`, offers nothing and finds nothing.

Only the dataclasses below cross the seam, never a database row. A source never writes to a directory: offices it
offers enter one organization's directory through the seed command, and its findings and closures enter that
organization's review queue as suggested changes a person approves or rejects (app/sources/sync.py).
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional, Protocol, runtime_checkable

#: The three answers of a status field (`new_patients`, `pedi`, `spanish`), as `app.models.Status` spells them.
STATUS_VALUES = ("accepted", "declined", "unknown")


@dataclass(frozen=True)
class ClosedState:
    """An office the source offers as already closed: why, since which day (when it knows), its own notes on the
    closure, and the `ref` of the office that took it over, when one did."""
    reason: str
    closed_on: Optional[date] = None
    notes: str = ""
    successor_ref: str = ""


@dataclass(frozen=True)
class SourceOffice:
    """One office a source offers. `ref` is the source's own stable id for it: the same office keeps the same
    `ref` from one run to the next. Text is plain text, already checked by the source; blank means not known."""
    ref: str
    name: str
    town: str
    state: str                      # two-letter US state code
    specialty: str = ""
    subspecialty: str = ""
    county: str = ""
    street: str = ""
    postal_code: str = ""
    phone: str = ""
    fax: str = ""
    website: str = ""
    booking_delay: str = ""
    new_patients: str = "unknown"   # one of STATUS_VALUES
    pedi: str = "unknown"
    spanish: str = "unknown"
    lat: Optional[float] = None     # both or neither
    lon: Optional[float] = None
    notes: str = ""                 # the office's own notes line
    languages: tuple = ()           # languages the staff speak, Spanish included when the record lists it
    # The office's insurance answers: (insurer, line, status) each, status one of STATUS_VALUES; line is the
    # insurer's line ("Commercial", "Medicaid", ...) the answer is for, blank when the source does not say.
    insurance: tuple = ()
    closed: Optional[ClosedState] = None


@dataclass(frozen=True)
class Candidate:
    """One office to look up in the source, as an organization knows it (a row of a clinic's own list, say)."""
    name: str
    town: str = ""
    state: str = ""
    phone: str = ""
    street: str = ""
    postal_code: str = ""
    website: str = ""


@dataclass(frozen=True)
class Match:
    """The source's record for a candidate."""
    ref: str
    office: SourceOffice


@dataclass(frozen=True)
class CheckRequest:
    """One office an organization added that the source may check. `ref` is the source's id when a match gave
    one, else ''."""
    office_id: int
    name: str
    town: str = ""
    state: str = ""
    ref: str = ""


#: The fields a finding may suggest, by the source's names (the keys of `Finding.changes`).
FINDING_FIELDS = ("name", "specialty", "subspecialty", "phone", "fax", "website", "street", "booking_delay",
                  "new_patients", "pedi", "spanish")


@dataclass(frozen=True)
class Finding:
    """A change the source suggests for the office it knows as `ref`: {field: new value}, fields from
    `FINDING_FIELDS`. `note` says why, in a few plain words, for the reviewer."""
    ref: str
    changes: dict = field(default_factory=dict)
    note: str = ""


@dataclass(frozen=True)
class Closure:
    """The source says the office it knows as `ref` has closed (on `closed_on`, when it knows the day)."""
    ref: str
    reason: str
    closed_on: Optional[date] = None


@runtime_checkable
class DirectorySource(Protocol):
    """What a directory source answers. Every method returns at once with plain records; none writes to the
    API's database. `org` is the organization's short name (its slug): a source may use it to scope or record a
    request, and must never return another organization's data for it."""

    #: A short name for messages ("none", "file", ...).
    name: str

    def fetch_offices(self, *, states: Optional[Iterable[str]] = None,
                      since: Optional[datetime] = None) -> list[SourceOffice]:
        """The offices the source offers, for seeding a directory: those in `states` (two-letter codes) when
        given, changed since `since` when the source knows dates."""
        ...

    def find_office(self, candidate: Candidate) -> Optional[Match]:
        """The source's one record for `candidate`, or None when it has none or more than one could be meant."""
        ...

    def request_check(self, org: str, offices: Sequence[CheckRequest]) -> int:
        """Ask the source to check offices `org` added. Returns at once with how many it accepted; the answers,
        if any, come back later as findings and closures."""
        ...

    def findings(self, org: str, refs: Sequence[str], *, since: Optional[datetime] = None) -> list[Finding]:
        """Suggested changes for the offices `org` holds under `refs`."""
        ...

    def closures(self, org: str, refs: Sequence[str], *, since: Optional[datetime] = None) -> list[Closure]:
        """Offices among `refs` the source says have closed."""
        ...


class NullSource:
    """The default: no shared directory. Offers nothing, finds nothing, accepts check requests and drops them,
    and has no findings or closures. With it, the API behaves exactly as if no seam existed."""

    name = "none"

    def fetch_offices(self, *, states=None, since=None) -> list[SourceOffice]:
        return []

    def find_office(self, candidate: Candidate) -> Optional[Match]:
        return None

    def request_check(self, org: str, offices: Sequence[CheckRequest]) -> int:
        return len(offices)  # accepted, and dropped: nothing will ever check them

    def findings(self, org: str, refs: Sequence[str], *, since=None) -> list[Finding]:
        return []

    def closures(self, org: str, refs: Sequence[str], *, since=None) -> list[Closure]:
        return []
