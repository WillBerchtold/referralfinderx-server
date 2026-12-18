"""Every foreign key is indexed.

The models declare an index for every foreign key, so a database built from
the baseline revision (which is built from the models) carries them all. These
tests guard the next foreign key somebody adds: it lands unindexed, a test
fails, and whoever added it decides on purpose.

The rule is the Supabase advisor's own (unindexed_foreign_keys): a foreign key
is covered when some index -- a primary key and a unique constraint are
indexes too -- starts with the key's columns, in the key's order. For a
single-column key that is "the column leads an index". For a composite key such
as (org_id, group_id) it is the whole prefix: an index on (org_id, name) does
not cover it, and neither does one on (group_id, org_id). The directory shape
is built from composite keys, so both are checked here.
"""
from sqlalchemy import Column, UniqueConstraint

from app import models  # noqa: F401  -- registers every table on Base.metadata
from app.db import Base


def _leading_runs(table):
    """For every index, the primary key and every unique constraint on `table`:
    the plain columns it starts with, in order.

    An expression ends the run, as it does in pg_index.indkey (which records it
    as 0): (org_id, lower(name)) leads with (org_id,) and nothing more."""
    runs = []
    for ix in table.indexes:
        run = []
        for expr in ix.expressions:
            if not isinstance(expr, Column):
                break
            run.append(expr.name)
        runs.append(tuple(run))
    runs.append(tuple(c.name for c in table.primary_key.columns))
    for constraint in table.constraints:
        if isinstance(constraint, UniqueConstraint):
            runs.append(tuple(c.name for c in constraint.columns))
    for col in table.columns:
        if col.unique:
            runs.append((col.name,))
    return [run for run in runs if run]


def _covered(table, columns):
    columns = tuple(columns)
    return any(run[:len(columns)] == columns for run in _leading_runs(table))


def _key_columns(fk):
    """A foreign key constraint's own columns, in the key's order."""
    return tuple(element.parent.name for element in fk.elements)


# Foreign keys covered by an index the models cannot express portably, named
# "table.column" (single-column) or "table.constraint_name" (composite). None
# today; an entry here must name a key that exists and is not already covered.
COVERED_IN_PRODUCTION_ONLY: dict[str, str] = {}


def test_every_single_column_foreign_key_leads_an_index():
    """A column that is only part of a composite key is judged with its key,
    by the next test, not on its own."""
    unindexed = []
    for table in Base.metadata.tables.values():
        for fk in table.foreign_key_constraints:
            columns = _key_columns(fk)
            if len(columns) != 1:
                continue
            key = f"{table.name}.{columns[0]}"
            if not _covered(table, columns) and key not in COVERED_IN_PRODUCTION_ONLY:
                unindexed.append(key)
    assert unindexed == [], f"foreign keys with no index: {unindexed}"


def test_every_composite_foreign_key_leads_an_index_in_order():
    """(org_id, group_id) needs an index, primary key or unique that starts
    with org_id then group_id -- the rule the Supabase advisor applies."""
    unindexed = []
    for table in Base.metadata.tables.values():
        for fk in table.foreign_key_constraints:
            columns = _key_columns(fk)
            if len(columns) < 2:
                continue
            key = f"{table.name}.{fk.name}"
            if not _covered(table, columns) and key not in COVERED_IN_PRODUCTION_ONLY:
                unindexed.append(f"{key} {columns}")
    assert unindexed == [], f"composite foreign keys with no index leading with their columns: {unindexed}"


def test_the_rule_reads_order_and_expressions():
    """The two ways a near-miss index could pass for cover, held shut."""
    groups = Base.metadata.tables["directory_groups"]
    # ix_directory_groups_org_name is (org_id, lower(name)): it leads with
    # org_id and nothing more, so it could never cover a key on (org_id, name).
    assert ("org_id",) in _leading_runs(groups)
    assert not _covered(groups, ("org_id", "name"))
    offices = Base.metadata.tables["offices"]
    assert _covered(offices, ("org_id", "group_id", "practice_id"))
    assert not _covered(offices, ("group_id", "org_id"))


def test_the_production_only_list_names_real_uncovered_foreign_keys():
    """The allow-list above must not outlive the keys it excuses, nor excuse a
    key the models already cover."""
    keys = {}
    for table in Base.metadata.tables.values():
        for fk in table.foreign_key_constraints:
            columns = _key_columns(fk)
            name = f"{table.name}.{columns[0]}" if len(columns) == 1 else f"{table.name}.{fk.name}"
            keys[name] = (table, columns)
    stale = set(COVERED_IN_PRODUCTION_ONLY) - set(keys)
    assert stale == set(), f"allow-listed keys that no longer exist: {stale}"
    redundant = {k for k in COVERED_IN_PRODUCTION_ONLY if _covered(*keys[k])}
    assert redundant == set(), f"allow-listed keys the models already cover: {redundant}"
