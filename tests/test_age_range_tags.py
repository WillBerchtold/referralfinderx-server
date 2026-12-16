"""A program row never turns office-wide when tags merge or are deleted.
Every name is synthetic."""

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from app import age_filter
from app.ages import canonical_range_token
from app.models import AgeRange, DirectorySource, Organization, Tag
from ._specialty_links import turn_on_specialty_links

from ._age_helpers import office, person, rng, tag


def _cite(db, subject, token):
    # The subject's organization turns specialty links on first.
    org = db.get(Organization, subject.org_id)
    if not org.specialty_links:
        turn_on_specialty_links(org)
        db.flush()
    kw = {"office_id": subject.id} if hasattr(subject, "provider_name") else {"provider_id": subject.id}
    s = DirectorySource(org_id=subject.org_id, field="age_range", value=token,
                        source_url="https://example.org/ages", source_class="official-site", **kw)
    db.add(s)
    db.flush()
    return s


def _state(db, subject_id):
    db.expire_all()
    return sorted((r.min_age_months, r.under_age_months, r.tag_id)
                  for r in db.query(AgeRange).filter(AgeRange.office_id == subject_id))


def test_rows_move_to_the_survivor_and_citations_are_rekeyed(db_session, seeded):
    org = seeded["org"]
    old, survivor = tag(db_session, org, "Kids Counseling"), tag(db_session, org, "Child Counseling")
    o = office(db_session, org, "Merge Office")
    rng(db_session, o, 36, 216, tag_id=old.id, source_url="https://example.org/ages")
    cite = _cite(db_session, o, canonical_range_token(36, 216, tag_type="service", tag_name="Kids Counseling"))
    p = person(db_session, org, "Dr. Merge Person")
    rng(db_session, p, 60, 156, tag_id=old.id)
    db_session.commit()

    age_filter.repoint_age_range_tags(db_session, org.id, [old.id], survivor.id)
    db_session.commit()
    assert _state(db_session, o.id) == [(36, 216, survivor.id)]
    assert db_session.query(AgeRange).filter_by(provider_id=p.id).one().tag_id == survivor.id
    assert db_session.get(DirectorySource, cite.id).value == "36-216|service:Child Counseling"


def test_two_tags_with_identical_ranges_merge_cleanly(db_session, seeded):
    org = seeded["org"]
    a, b = tag(db_session, org, "Adult Outpatient"), tag(db_session, org, "Adult OP")
    o = office(db_session, org, "Fold Office")
    rng(db_session, o, 216, None, tag_id=a.id, source_url="https://example.org/a")
    rng(db_session, o, 216, None, tag_id=b.id, source_url="https://example.org/b")
    ca = _cite(db_session, o, "216-|service:Adult Outpatient")
    cb = _cite(db_session, o, "216-|service:Adult OP")
    db_session.commit()

    age_filter.repoint_age_range_tags(db_session, org.id, [b.id], a.id)
    db_session.commit()
    assert _state(db_session, o.id) == [(216, None, a.id)]
    # Both citations stay, re-keyed to the survivor's program.
    assert db_session.get(DirectorySource, ca.id).value == "216-|service:Adult Outpatient"
    assert db_session.get(DirectorySource, cb.id).value == "216-|service:Adult Outpatient"


def test_a_moved_row_overlapping_a_different_survivor_row_refuses_and_changes_nothing(db_session, seeded):
    org = seeded["org"]
    a, b = tag(db_session, org, "Teen Program"), tag(db_session, org, "Youth Program")
    fine = office(db_session, org, "Fine Office")
    rng(db_session, fine, 156, 216, tag_id=b.id)
    clash = office(db_session, org, "Clash Office")
    rng(db_session, clash, 156, 228, tag_id=a.id)
    rng(db_session, clash, 144, 216, tag_id=b.id)
    db_session.commit()
    before = (_state(db_session, fine.id), _state(db_session, clash.id))

    with pytest.raises(HTTPException) as e:
        age_filter.repoint_age_range_tags(db_session, org.id, [b.id], a.id)
    assert e.value.status_code == 409
    assert e.value.detail == "These programs hold different ages at Clash Office. Settle the ages first."
    db_session.rollback()
    assert (_state(db_session, fine.id), _state(db_session, clash.id)) == before


def test_a_tag_delete_while_a_range_names_it_refuses(db_session, seeded):
    org = seeded["org"]
    t = tag(db_session, org, "Named Program")
    for i in range(2):
        rng(db_session, office(db_session, org, f"Holder {i}"), 216, None, tag_id=t.id)
    unused = tag(db_session, org, "Unused Program")
    db_session.commit()

    with pytest.raises(HTTPException) as e:
        age_filter.refuse_tag_delete(db_session, org.id, t.id)
    assert e.value.status_code == 409
    assert e.value.detail == "This program still holds ages seen at 2 offices. Move or clear them first."
    age_filter.refuse_tag_delete(db_session, org.id, unused.id)   # no range: no refusal

    # The NO ACTION key is the backstop.
    db_session.delete(db_session.get(Tag, t.id))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()
    assert db_session.query(AgeRange).filter(AgeRange.tag_id == t.id).count() == 2


def test_no_path_leaves_a_program_row_untagged(db_session, seeded):
    org = seeded["org"]
    a, b, c = (tag(db_session, org, n) for n in ("P One", "P Two", "P Three"))
    o = office(db_session, org, "Many Programs")
    rng(db_session, o, 0, 36, tag_id=b.id)
    rng(db_session, o, 36, 216, tag_id=c.id)
    rng(db_session, o, 216, None, tag_id=a.id)
    db_session.commit()
    tagged_before = db_session.query(AgeRange).filter(AgeRange.tag_id.isnot(None)).count()
    age_filter.repoint_age_range_tags(db_session, org.id, [b.id, c.id], a.id)
    db_session.commit()
    assert db_session.query(AgeRange).filter(AgeRange.tag_id.is_(None)).count() == 0
    assert db_session.query(AgeRange).filter(AgeRange.tag_id.isnot(None)).count() == tagged_before
    assert _state(db_session, o.id) == [(0, 36, a.id), (36, 216, a.id), (216, None, a.id)]


def test_repoint_is_scoped_to_the_organization(db_session, seeded):
    from app.models import Organization
    other = Organization(name="Synthetic Tag Other", slug="synthetic-tag-other")
    db_session.add(other)
    db_session.flush()
    theirs = tag(db_session, other, "Their Program")
    o = office(db_session, other, "Their Office")
    rng(db_session, o, 0, 216, tag_id=theirs.id)
    mine = tag(db_session, seeded["org"], "My Program")
    db_session.commit()
    with pytest.raises(HTTPException):
        age_filter.repoint_age_range_tags(db_session, seeded["org"].id, [theirs.id], mine.id)
    db_session.rollback()
    assert _state(db_session, o.id) == [(0, 216, theirs.id)]
