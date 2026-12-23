"""The clinic's whole list as a spreadsheet (CSV), in the columns the list import reads (app/list_import.py), so the
file can be loaded again: one row per open office, the import's own column names, one `insurer:` column per plan the
clinic shows.

Each value is written the way the import reads it back as the same value. The web app knows the file by its header and
says so with the load (`own_list`), so the rules for brackets, long cells, plan names and towns are for this file only:

* **Town.** A Census town is written with its state and county, in the first of its written forms that the import's
  own rule (`list_load.town_answer`) answers with that very town: two towns of one county can share a name.
* **Doctor.** Several are separated by ";". A name or credentials the import would read another way are written as
  "Rita Ames [LMHCA]", which it takes as written.
* **Subspecialty and tags** are one text on the office. It goes under `tags` when it is a plain list of names, else
  as it stands under `subspecialty`.
* **Ages seen** are the office's own, in the words the directory shows. Ages for one program or one doctor are not in
  the file: the column speaks for the whole office.
* **Formulas.** A spreadsheet program runs a cell that starts with = + - or @. Such a cell gets an apostrophe in
  front, and one that already has apostrophes there gets one more, so taking one off gives back what was written.

`Export.chunks` reads a few hundred offices at a time and ends its transaction before each piece is sent, so a large
list is never held in memory and no connection waits on a slow download.
"""
from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterator

from sqlalchemy import and_, func
from sqlalchemy.orm import Session

from . import ages, geo_reference, insurance_tree, insurance_tree_read, list_load, reserved_read, standard_names
from .list_import import INSURER_PREFIX
from .models import (
    AgeRange,
    Office,
    OfficeInsuranceNodeAnswer,
    OfficeInsuranceStatus,
    OfficeProvider,
    Provider,
    Status,
    Town,
)

# The import's names for its columns (list_import.COLUMNS), in the order a person reads an office.
COLUMNS = ("name", "specialty", "subspecialty", "tags", "doctor", "street", "town", "state", "postal code", "county",
           "phone", "fax", "website", "new patients", "wait time", "children", "ages seen", "Spanish")
CHUNK_OFFICES = 500

_ANSWER = {Status.accepted: "Yes", Status.declined: "No"}

# The start of a cell a spreadsheet program would run, after any apostrophes and blanks. The web app's import takes
# one apostrophe off a cell of this same shape, so the blanks are the ones a browser's \s matches (and U+200B).
_FORMULA = re.compile(r"'*[ \t\r\n\v\f\u00a0\u1680\u2000-\u200b\u2028\u2029\u202f\u205f\u3000\ufeff]*"
                      r"[=+\-@\t\r\uff1d\uff0b\uff0d\uff20]")


def cell(value) -> str:
    """One value as a cell that no spreadsheet program runs."""
    text = value or ""
    return f"'{text}" if _FORMULA.match(text) else text


def _csv(rows) -> str:
    out = io.StringIO()
    csv.writer(out).writerows([cell(v) for v in row] for row in rows)
    return out.getvalue()


def doctor_text(full_name: str, credentials: str) -> str:
    """One doctor as `list_load.doctors_in` reads them back. Square brackets mark the credentials there, so any the
    clinic typed itself become round ones."""
    full_name, credentials = (v.replace("[", "(").replace("]", ")") for v in (full_name, credentials))
    plain = f"{full_name}, {credentials}" if credentials else full_name
    read = [(d.full_name, d.credentials) for d in list_load.doctors_in(plain, own_list=True)]
    return plain if read == [(full_name, credentials)] else f"{full_name} [{credentials}]"


def _tag_cells(text: str) -> tuple[str, str]:
    """(subspecialty, tags) for an office's one stored text."""
    return ("", text) if ", ".join(list_load.split_tags(text)) == text else (text, "")


class _TownCells:
    """(town, state, county) for an office; each different town, place and ZIP is worked out once."""

    def __init__(self):
        self._kept: dict = {}

    def of(self, office, town) -> tuple[str, str, str]:
        if town is None:
            return office.location or "", "", ""
        if not town.geoid or geo_reference.town(town.geoid) is None:
            return town.name, town.state or "", town.county or ""
        zip5 = (office.postal_code or "").strip()[:5]
        zip5 = zip5 if re.fullmatch(r"[0-9]{5}", zip5) else ""
        key = (town.geoid, office.place_alias_id, zip5)
        if key not in self._kept:
            self._kept[key] = self._written(*key, office.location or "")
        return self._kept[key]

    @staticmethod
    def _written(geoid: str, place_id, zip5: str, shown: str) -> tuple[str, str, str]:
        ref = geo_reference.reference()
        town = ref.towns[geoid]
        state, county = town["state"], ref.counties[town["county_id"]]["name"]
        place = ref.places.get(place_id) if place_id else None
        forms = [place["card"]] if place else [town["display"], town["label"], f"{town['name']} {town['kind']}"]
        for form in forms:
            got = list_load.town_answer(list_load._Towns.written(form), state, zip5, county)
            if got.outcome == standard_names.STANDARD and got.standard["geoid"] == geoid \
                    and (got.standard.get("place_id") == place_id or got.standard["name"] == shown):
                return form, state, county
        return forms[0], state, county


class Export:
    """One download: which offices and plans it holds is fixed when it is made, then it is read piece by piece."""

    def __init__(self, db: Session, org_id: str):
        self.db = db
        self.org_id = org_id
        self.office_ids = [i for (i,) in self._offices(Office.id).order_by(func.lower(Office.provider_name),
                                                                          Office.id)]
        self.plans = [tuple(p) for p in insurance_tree_read._shown_plans(db, org_id)]
        self.node_answers = db.query(OfficeInsuranceNodeAnswer.office_id).filter(
            OfficeInsuranceNodeAnswer.org_id == org_id).first() is not None
        self._tree = insurance_tree_read.tree(db) if self.node_answers else None
        self._towns = _TownCells()

    def _offices(self, *columns):
        return self.db.query(*columns).filter(Office.org_id == self.org_id, Office.is_closed.is_(False),
                                              reserved_read.shown(self.org_id))

    def chunks(self) -> Iterator[str]:
        # The mark at the start tells Excel the file is UTF-8, so accented names come up right.
        yield "\ufeff" + _csv([[*COLUMNS, *(INSURER_PREFIX + name for _id, name, _node in self.plans)]])
        for start in range(0, len(self.office_ids), CHUNK_OFFICES):
            rows = self._rows(self.office_ids[start:start + CHUNK_OFFICES])
            # The read ends here, before the piece is sent: nothing waits in a transaction on a slow download.
            self.db.commit()
            yield _csv(rows)

    def _rows(self, ids: list) -> list[list[str]]:
        found = {row.id: row for row in self._offices(
            Office.id, Office.provider_name, Office.specialty, Office.subspecialty, Office.location, Office.phone,
            Office.fax, Office.new_patients, Office.pedi, Office.spanish, Office.website, Office.address_line,
            Office.postal_code, Office.town_id, Office.place_alias_id, Office.booking_delay).filter(Office.id.in_(ids))}
        town_ids = {row.town_id for row in found.values() if row.town_id}
        towns = {t.id: t for t in self.db.query(Town.id, Town.name, Town.state, Town.county, Town.geoid).filter(
            Town.org_id == self.org_id, Town.id.in_(town_ids))} if town_ids else {}
        doctors, answers, seen = self._doctors(ids), self._answers(ids), self._ages(ids)
        out = []
        for office_id in ids:
            row = found.get(office_id)
            if row is None:
                continue  # removed or closed since the download began
            subspecialty, tags = _tag_cells(row.subspecialty or "")
            town, state, county = self._towns.of(row, towns.get(row.town_id))
            answered = answers.get(office_id, {})
            out.append([row.provider_name, row.specialty, subspecialty, tags, "; ".join(doctors.get(office_id, ())),
                        row.address_line, town, state, row.postal_code, county, row.phone, row.fax, row.website,
                        _ANSWER.get(row.new_patients, ""), row.booking_delay, _ANSWER.get(row.pedi, ""),
                        ages.format_ranges(seen.get(office_id, [])), _ANSWER.get(row.spanish, ""),
                        *(_ANSWER.get(answered.get(name), "") for _id, name, _node in self.plans)])
        return out

    def _doctors(self, ids: list) -> dict:
        out: dict = {}
        for office_id, full_name, credentials in (
                self.db.query(OfficeProvider.office_id, Provider.full_name, Provider.credentials)
                .join(Provider, and_(Provider.org_id == self.org_id, Provider.id == OfficeProvider.provider_id))
                .filter(OfficeProvider.org_id == self.org_id, OfficeProvider.office_id.in_(ids))
                .order_by(OfficeProvider.office_id, func.lower(Provider.last_name), Provider.full_name, Provider.id)):
            out.setdefault(office_id, []).append(doctor_text(full_name, credentials or ""))
        return out

    def _ages(self, ids: list) -> dict:
        out: dict = {}
        for office_id, low, under in self.db.query(
                AgeRange.office_id, AgeRange.min_age_months, AgeRange.under_age_months).filter(
                AgeRange.org_id == self.org_id, AgeRange.office_id.in_(ids), AgeRange.tag_id.is_(None)):
            out.setdefault(office_id, []).append((low, under))
        return out

    def _answers(self, ids: list) -> dict:
        """{office id: {plan name: status}}, an answer given for a whole insurer or program included."""
        names = {plan_id: name for plan_id, name, _node in self.plans}
        out: dict = {}
        for office_id, plan_id, status in self.db.query(
                OfficeInsuranceStatus.office_id, OfficeInsuranceStatus.plan_id, OfficeInsuranceStatus.status).filter(
                OfficeInsuranceStatus.office_id.in_(ids)):
            if plan_id in names:
                out.setdefault(office_id, {})[names[plan_id]] = status
        if self.node_answers:
            given: dict = {}
            for office_id, node_id, status in self.db.query(
                    OfficeInsuranceNodeAnswer.office_id, OfficeInsuranceNodeAnswer.node_id,
                    OfficeInsuranceNodeAnswer.status).filter(
                    OfficeInsuranceNodeAnswer.org_id == self.org_id, OfficeInsuranceNodeAnswer.office_id.in_(ids)):
                given.setdefault(office_id, {})[node_id] = status
            plans = [(name, node) for _id, name, node in self.plans]
            for office_id, nodes in given.items():
                out[office_id], _partial = insurance_tree.roll_office(self._tree, plans, out.get(office_id, {}), nodes)
        return out
