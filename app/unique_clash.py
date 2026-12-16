"""Is this `IntegrityError` one named unique constraint, and nothing else?

A route that checks a unique value in Python and then writes it has a window:
two requests at once both pass the check, and the database's own constraint
refuses the second (Postgres 23505). Unanswered, that reaches
`main.db_error_guard` as a 500 "Something went wrong" (`POST /saved-filters`,
`PATCH /saved-filters/{id}`).

A route answers that clash as it answers the sequential one only when the
error is *the* constraint it checked: any other integrity error (NOT NULL, a
foreign key, a CHECK, a different unique constraint) is a real bug and still
raises. Postgres names the constraint (`diag.constraint_name`); SQLite does
not, so there the message's column list is matched against the constraint's
own columns in the model metadata.
"""
from sqlalchemy import Index, UniqueConstraint, select
from sqlalchemy.exc import IntegrityError

from .db import Base

UNIQUE_VIOLATION = "23505"


def _sqlite_messages(constraint: str) -> set[str]:
    """How SQLite words a failure of `constraint`: its columns as
    `table.col, ...`, or `index '<name>'` for an index over an expression
    (`func.lower(name)`). A primary key is named as Postgres names it,
    `<table>_pkey`. Empty when no unique constraint of that name exists."""
    for table in Base.metadata.tables.values():
        if constraint == f"{table.name}_pkey":
            return {", ".join(f"{table.name}.{col.name}" for col in table.primary_key.columns)}
        for col in table.columns:       # `Column(unique=True)`, named as Postgres names it
            if col.unique and constraint == f"{table.name}_{col.name}_key":
                return {f"{table.name}.{col.name}"}
        for item in list(table.constraints) + list(table.indexes):
            if item.name != constraint:
                continue
            if isinstance(item, UniqueConstraint) or (isinstance(item, Index) and item.unique):
                found = {f"index '{constraint}'"}
                if len(item.columns) == len(item.expressions if isinstance(item, Index) else item.columns):
                    found.add(", ".join(f"{table.name}.{col.name}" for col in item.columns))
                return found
    return set()


def is_unique_violation(exc: Exception, constraint) -> bool:
    """True only when `exc` (a SQLAlchemy `IntegrityError`) is a unique
    violation of the constraint named `constraint` (or of one of a tuple of
    names: a constraint a migration named differently from the model, such
    as `uq_users_username` beside create_all's `users_username_key`)."""
    if not isinstance(constraint, str):
        return any(is_unique_violation(exc, name) for name in constraint)
    orig = getattr(exc, "orig", None)
    if orig is None:
        return False
    pgcode = getattr(orig, "pgcode", None)
    if pgcode is not None:
        diag = getattr(orig, "diag", None)
        return pgcode == UNIQUE_VIOLATION and getattr(diag, "constraint_name", None) == constraint
    return any(str(orig) == f"UNIQUE constraint failed: {m}" for m in _sqlite_messages(constraint))


def insert_or_refind(db, row, constraint, refind):
    """Adds `row` in a savepoint. When exactly `constraint` (a name, or a
    tuple of names) refuses it -- a
    concurrent request wrote the same key first -- the savepoint is undone
    (nothing else this transaction holds is lost) and `refind()` answers:
    the row the other request wrote, as a sequential repeat finds it. Any
    other integrity error raises.

    On SQLite (tests and local runs; one writer) the row is simply added and
    flushed: pysqlite's SAVEPOINT can open the transaction itself and its
    RELEASE then commits it, which a caller that "never commits" must not do,
    and the pinned statement counts (tests/test_clinic_tags_sync.py) stay as
    they were. On Postgres the savepoint costs two statements per insert."""
    if db.get_bind().dialect.name != "postgresql":
        db.add(row)
        db.flush()
        return row
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError as exc:
        if not is_unique_violation(exc, constraint):
            raise
        return refind()
    return row


def lock_rows(db, model, ids) -> None:
    """`SELECT ... FOR UPDATE` on `model`'s rows `ids`, in id order (so two
    requests locking overlapping sets cannot deadlock), re-reading each.
    The second of two requests waits for the first to commit, then reads
    what it wrote. A no-op on SQLite, which has one writer (and whose pinned
    statement counts stay as they were)."""
    wanted = sorted({i for i in ids if i is not None})
    if wanted and db.get_bind().dialect.name == "postgresql":
        db.execute(select(model).where(model.id.in_(wanted)).order_by(model.id)
                   .with_for_update().execution_options(populate_existing=True)).scalars().all()


TAG_KEYS = ("uq_tags_org_vocab_key", "uq_tags_org_type_name")


def refind_tag(db, org_id: str, key: str, kind: str, name: str):
    """The tag a concurrent request created for `key` (or, keyless, with the
    same kind and name) -- what a sequential repeat of the lookup finds."""
    from sqlalchemy import func

    from .models import Tag

    return (db.query(Tag).filter(Tag.org_id == org_id, Tag.vocab_key == key).order_by(Tag.id).first()
            or db.query(Tag).filter(Tag.org_id == org_id, Tag.tag_type == kind,
                                    func.lower(Tag.name) == name.lower()).order_by(Tag.id).first())


def once_more_on_clash(db, constraints, run, reset=None):
    """`run()`, and when exactly one of `constraints` refuses its write -- a
    concurrent request wrote the same key between `run`'s own check and its
    commit -- the transaction is undone and `run()` goes once more: its
    checks now see the other request's row and answer what a sequential
    repeat answers (a no-op, an update, or the route's own 409). Any other
    integrity error, or a second clash, raises. Only for a `run` whose every
    effect is in this transaction (nothing sent, nothing outside it).
    `reset(db)` clears what the session remembers of the undone transaction
    (ticket_flow's lock trace) before the second run."""
    try:
        return run()
    except IntegrityError as exc:
        db.rollback()
        if not is_unique_violation(exc, constraints):
            raise
        if reset is not None:
            reset(db)
    return run()


def unique_keys_of(*tables: str) -> tuple[str, ...]:
    """Every unique key of `tables` by the name Postgres reports: the primary
    key (`<table>_pkey`), each `Column(unique=True)` (`<table>_<col>_key`) and
    each named unique constraint or unique index."""
    names: list[str] = []
    for name in tables:
        table = Base.metadata.tables[name]
        names.append(f"{name}_pkey")
        names += [f"{name}_{col.name}_key" for col in table.columns if col.unique]
        names += [item.name for item in list(table.constraints) + list(table.indexes)
                  if item.name and (isinstance(item, UniqueConstraint)
                                    or (isinstance(item, Index) and item.unique))]
    return tuple(dict.fromkeys(names))
