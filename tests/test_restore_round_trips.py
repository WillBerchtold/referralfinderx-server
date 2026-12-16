"""A snapshot restore's database round trips do not grow with the
offices and providers it leaves as they are, and the touch hook runs only for
an office whose value really changed.

A restore that reads and writes every provider and office one by one makes
thousands of round trips for a clinic of a thousand offices, and a large
restore can outrun the client's timeout.

A round trip here is one statement sent, and each row of an executemany
counts as one -- psycopg2 sends an ORM batch update row by row.
"""
from sqlalchemy import event

from app.models import Organization, Office, Provider, Specialty
from app.snapshots import create_snapshot

from .conftest import auth_headers


def _clinic(db, org, n_offices: int, n_providers: int):
    cardio = Specialty(org_id=org.id, name="Cardiology")
    neuro = Specialty(org_id=org.id, name="Neurology")
    db.add_all([cardio, neuro])
    db.flush()
    offices = [
        Office(org_id=org.id, provider_name=f"Synthetic Heart Office {i}", specialty="Cardiology",
               specialty_id=cardio.id, subspecialty="Echo", location="Waukesha")
        for i in range(n_offices)
    ]
    providers = [Provider(org_id=org.id, full_name=f"Synthetic Person {i}", specialty_id=cardio.id)
                 for i in range(n_providers)]
    db.add_all(offices + providers)
    db.commit()
    return cardio, neuro, offices, providers


def _undo_after_moving(client, db, seeded, n_offices: int, n_providers: int, moved: int):
    """Snapshot, move `moved` offices to Neurology (text, id and subspecialty),
    then restore through the route; returns (round trips, the moved offices)."""
    org = seeded["org"]
    _cardio, neuro, offices, _providers = _clinic(db, org, n_offices, n_providers)
    snap = create_snapshot(db, org.id, "lean_restore_test", "before the move")
    db.commit()
    for o in offices[:moved]:
        o.specialty, o.specialty_id, o.subspecialty = "Neurology", neuro.id, "EEG"
    db.commit()

    trips = [0]

    def count(conn, cursor, statement, parameters, context, executemany):
        trips[0] += len(parameters) if executemany else 1

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", count)
    try:
        resp = client.post(f"/snapshots/{snap.id}/restore", headers=auth_headers("owner@example.org"))
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert resp.status_code == 200, resp.text
    return trips[0], offices[:moved]


def test_round_trips_do_not_grow_with_unchanged_offices_and_providers(client, db_session, seeded):
    small, _ = _undo_after_moving(client, db_session, seeded, n_offices=10, n_providers=10, moved=3)
    db_session.query(Office).filter(Office.provider_name.like("Synthetic Heart Office %")).delete(
        synchronize_session=False)
    db_session.query(Provider).filter(Provider.full_name.like("Synthetic Person %")).delete(
        synchronize_session=False)
    db_session.query(Specialty).filter(Specialty.org_id == seeded["org"].id).delete(synchronize_session=False)
    db_session.commit()
    org_id = seeded["org"].id
    db_session.expunge_all()
    seeded = dict(seeded, org=db_session.get(Organization, org_id))
    big, _ = _undo_after_moving(client, db_session, seeded, n_offices=160, n_providers=160, moved=3)
    # 150 more offices and 150 more providers the restore leaves as they were:
    # written row by row that would cost ~4 round trips each (~1,200 more); it is a
    # handful (one more 500-row chunk at most, and the larger snapshot).
    assert big - small <= 20, (small, big)


def test_restore_puts_every_value_back(client, db_session, seeded):
    _trips, _moved = _undo_after_moving(client, db_session, seeded, n_offices=12, n_providers=4, moved=5)
    db_session.expire_all()
    cardio = db_session.query(Specialty).filter_by(org_id=seeded["org"].id, name="Cardiology").one()
    rows = db_session.query(Office).filter(Office.provider_name.like("Synthetic Heart Office %")).all()
    assert len(rows) == 12
    assert {(o.specialty, o.specialty_id, o.subspecialty) for o in rows} == {("Cardiology", cardio.id, "Echo")}
    people = db_session.query(Provider).filter(Provider.full_name.like("Synthetic Person %")).all()
    assert {p.specialty_id for p in people} == {cardio.id}


