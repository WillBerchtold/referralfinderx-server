"""Checks and indexes the schema has on PostgreSQL only.

Each one uses something SQLite cannot evaluate or build (`~` regular
expressions, `btrim`, `jsonb_typeof`, a descending partial index), so it is
attached to its table with `ddl_if(dialect="postgresql")`: `create_all` and
the baseline revision build it on PostgreSQL and leave it out on SQLite, where
the application's own validation is the only guard. `app/models.py` calls
`attach` once, after every model is declared.
"""
from __future__ import annotations

from sqlalchemy import CheckConstraint, Index, MetaData, text

_URL = "{col} = '' OR {col} ~ '^https?://'"
_TRIMMED = "{col} = btrim({col}) AND {col} <> ''"
_TRIMMED_OR_BLANK = "{col} = btrim({col})"
_STATE = "{col} = '' OR {col} ~ '^[A-Z]{{2}}$'"
_NPI = "{col} = '' OR {col} ~ '^[0-9]{{10}}$'"
_POSTAL = "{col} = '' OR {col} ~ '^[0-9]{{5}}(-[0-9]{{4}})?$'"
_OBJECT = "jsonb_typeof({col}) = 'object'"


def _c(pattern: str, col: str) -> str:
    return pattern.format(col=col)


#: table -> [(constraint name, condition)]
CHECKS: dict[str, list[tuple[str, str]]] = {
    "offices": [
        ("ck_offices_provider_name", _c(_TRIMMED, "provider_name")),
        ("ck_offices_postal_code", _c(_POSTAL, "postal_code")),
        ("ck_offices_touched_fields", _c(_OBJECT, "touched_fields")),
    ],
    "office_closures": [
        ("ck_closure_date_not_future", "closed_on IS NULL OR closed_on <= current_date"),
    ],
    "office_aliases": [
        ("ck_office_aliases_alias", _c(_TRIMMED, "alias")),
    ],
    "towns": [
        ("ck_towns_state", _c(_STATE, "state")),
        ("ck_towns_county", _c(_TRIMMED_OR_BLANK, "county")),
    ],
    "directory_groups": [
        ("ck_directory_groups_name", _c(_TRIMMED, "name")),
        ("ck_directory_groups_legal_name", _c(_TRIMMED_OR_BLANK, "legal_name")),
        ("ck_directory_groups_website_url", _c(_URL, "website")),
        ("ck_directory_groups_npi", _c(_NPI, "npi")),
        ("ck_directory_groups_touched_fields", _c(_OBJECT, "touched_fields")),
        ("ck_directory_groups_business_record_state", _c(_STATE, "business_record_state")),
    ],
    "group_aliases": [
        ("ck_group_aliases_alias", _c(_TRIMMED, "alias")),
        ("ck_group_aliases_source_url", _c(_URL, "source_url")),
    ],
    "practices": [
        ("ck_practices_touched_fields", _c(_OBJECT, "touched_fields")),
        ("ck_practices_name", _c(_TRIMMED, "name")),
        ("ck_practices_website_url", _c(_URL, "website")),
    ],
    "facilities": [
        ("ck_facilities_touched_fields", _c(_OBJECT, "touched_fields")),
        ("ck_facilities_name", _c(_TRIMMED_OR_BLANK, "name")),
        ("ck_facilities_state", _c(_STATE, "state")),
        ("ck_facilities_postal_code", _c(_POSTAL, "postal_code")),
        ("ck_facilities_website_url", _c(_URL, "website")),
        ("ck_facilities_npi", _c(_NPI, "npi")),
    ],
    "providers": [
        ("ck_providers_touched_fields", _c(_OBJECT, "touched_fields")),
        ("ck_providers_full_name", _c(_TRIMMED, "full_name")),
        ("ck_providers_npi", _c(_NPI, "npi")),
        ("ck_providers_bio_url", _c(_URL, "bio_url")),
    ],
    "provider_licenses": [
        ("ck_provider_licenses_state", "state ~ '^[A-Z]{2}$'"),
        ("ck_provider_licenses_number", _c(_TRIMMED, "number")),
        ("ck_provider_licenses_touched_fields", _c(_OBJECT, "touched_fields")),
        ("ck_provider_licenses_source_url", _c(_URL, "source_url")),
    ],
    "office_providers": [
        ("ck_office_providers_source_url", _c(_URL, "source_url")),
    ],
    "provider_affiliations": [
        ("ck_provider_affiliations_name", _c(_TRIMMED_OR_BLANK, "name")),
        ("ck_provider_affiliations_touched_fields", _c(_OBJECT, "touched_fields")),
        ("ck_provider_affiliations_source_url", _c(_URL, "source_url")),
    ],
    "tags": [
        ("ck_tags_name", _c(_TRIMMED, "name")),
        ("ck_tags_abbreviation", _c(_TRIMMED_OR_BLANK, "abbreviation")),
    ],
    "provider_tags": [("ck_provider_tags_source_url", _c(_URL, "source_url"))],
    "office_tags": [("ck_office_tags_source_url", _c(_URL, "source_url"))],
    "facility_tags": [("ck_facility_tags_source_url", _c(_URL, "source_url"))],
    "practice_tags": [("ck_practice_tags_source_url", _c(_URL, "source_url"))],
    "group_tags": [("ck_group_tags_source_url", _c(_URL, "source_url"))],
    "contact_lines": [
        ("ck_contact_lines_label", _c(_TRIMMED, "label")),
        ("ck_contact_lines_touched_fields", _c(_OBJECT, "touched_fields")),
        ("ck_contact_lines_source_url", _c(_URL, "source_url")),
    ],
    "directory_sources": [
        ("ck_directory_sources_field", _c(_TRIMMED, "field")),
        ("ck_directory_sources_url", "source_url ~ '^https?://'"),
    ],
    "directory_audit": [
        ("ck_directory_audit_sources", "jsonb_typeof(sources) = 'array'"),
    ],
    "ticket_messages": [
        ("ck_ticket_messages_kind", "kind IN ('reply', 'note')"),
    ],
}


def attach(metadata: MetaData) -> None:
    """Attach every Postgres-only check and index to its table (idempotent)."""
    for table_name, checks in CHECKS.items():
        table = metadata.tables[table_name]
        have = {c.name for c in table.constraints}
        for name, condition in checks:
            if name not in have:
                table.append_constraint(CheckConstraint(condition, name=name).ddl_if(dialect="postgresql"))
    tickets = metadata.tables["support_tickets"]
    if not any(i.name == "ix_support_tickets_escalated" for i in tickets.indexes):
        # Only the flagged rows, which are few; most of the index would be NULLs nobody asks about.
        Index("ix_support_tickets_escalated", tickets.c.org_id, tickets.c.escalated_at.desc(),
              postgresql_where=text("escalated_at IS NOT NULL")).ddl_if(dialect="postgresql")
