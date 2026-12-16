-- Revision 0001_baseline for postgresql: the whole schema on an empty database.
-- Generated once from app/models.py and frozen. Never edit a statement here:
-- a schema change is a new revision (see app/migrations/__init__.py).
-- Statements are separated by a line holding only ";;".

CREATE TABLE schema_migrations (
	revision VARCHAR(64) NOT NULL, 
	applied_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (revision)
)
;;
CREATE TYPE role AS ENUM ('lite', 'staff', 'steward', 'owner')
;;
CREATE TYPE status AS ENUM ('accepted', 'declined', 'unknown')
;;
CREATE TABLE organizations (
	id VARCHAR NOT NULL, 
	name VARCHAR NOT NULL, 
	slug VARCHAR NOT NULL, 
	access_code VARCHAR, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now(), 
	kind VARCHAR DEFAULT 'tenant' NOT NULL, 
	seeded_from_org_id VARCHAR, 
	seeded_at TIMESTAMP WITH TIME ZONE, 
	core_sync VARCHAR DEFAULT 'none' NOT NULL, 
	specialty_links BOOLEAN DEFAULT 'false' NOT NULL, 
	typed_tags BOOLEAN DEFAULT 'false' NOT NULL, 
	map_view BOOLEAN DEFAULT 'false' NOT NULL, 
	session_limit BOOLEAN DEFAULT 'true' NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_organizations_kind CHECK (kind IN ('tenant', 'core')), 
	CONSTRAINT ck_organizations_core_sync CHECK (core_sync IN ('none', 'fill_blanks', 'newer_verified', 'add_different')), 
	UNIQUE (slug), 
	UNIQUE (access_code), 
	CONSTRAINT fk_organizations_seeded_from_org_id FOREIGN KEY(seeded_from_org_id) REFERENCES organizations (id)
)
;;
CREATE INDEX ix_organizations_seeded_from_org_id ON organizations (seeded_from_org_id)
;;
CREATE UNIQUE INDEX uq_organizations_one_core ON organizations (kind) WHERE kind = 'core'
;;
CREATE TABLE insurance_nodes (
	id TEXT NOT NULL, 
	parent_id TEXT, 
	level TEXT NOT NULL, 
	name TEXT NOT NULL, 
	insurer TEXT NOT NULL, 
	line TEXT, 
	kind TEXT NOT NULL, 
	states TEXT[] DEFAULT '{}' NOT NULL, 
	official_ids JSONB DEFAULT '{}' NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_insurance_nodes_level_name UNIQUE (level, name), 
	CONSTRAINT ck_insurance_nodes_level CHECK (level IN ('insurer', 'line', 'network', 'product')), 
	CONSTRAINT ck_insurance_nodes_parent CHECK ((level = 'insurer') = (parent_id IS NULL)), 
	CONSTRAINT ck_insurance_nodes_kind CHECK (kind IN ('carrier', 'program')), 
	CONSTRAINT ck_insurance_nodes_line CHECK (line IS NULL OR line IN ('Commercial', 'Medicaid', 'Medicare', 'Duals')), 
	CONSTRAINT fk_insurance_nodes_parent_id FOREIGN KEY(parent_id) REFERENCES insurance_nodes (id)
)
;;
CREATE INDEX ix_insurance_nodes_parent_id ON insurance_nodes (parent_id)
;;
CREATE TABLE insurer_reference (
	version TEXT NOT NULL, 
	sha256 TEXT NOT NULL, 
	loaded_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (version)
)
;;
CREATE TABLE geo_counties (
	id TEXT NOT NULL, 
	state TEXT NOT NULL, 
	name TEXT NOT NULL, 
	PRIMARY KEY (id)
)
;;
CREATE TABLE geo_reference (
	version TEXT NOT NULL, 
	sha256 TEXT NOT NULL, 
	loaded_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (version)
)
;;
CREATE TABLE users (
	id VARCHAR NOT NULL, 
	org_id VARCHAR NOT NULL, 
	username VARCHAR NOT NULL, 
	email VARCHAR, 
	auth_email VARCHAR, 
	display_name VARCHAR, 
	role role NOT NULL, 
	auth_subject VARCHAR, 
	analytics_excluded BOOLEAN DEFAULT 'false' NOT NULL, 
	tutorial_dismissed_at TIMESTAMP WITH TIME ZONE, 
	first_signed_in_at TIMESTAMP WITH TIME ZONE, 
	sessions_valid_from TIMESTAMP WITH TIME ZONE, 
	sessions_kept_session VARCHAR, 
	disabled_at TIMESTAMP WITH TIME ZONE, 
	expires_at TIMESTAMP WITH TIME ZONE, 
	ui_prefs JSON, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now(), 
	PRIMARY KEY (id), 
	FOREIGN KEY(org_id) REFERENCES organizations (id), 
	UNIQUE (username), 
	UNIQUE (email), 
	UNIQUE (auth_email), 
	UNIQUE (auth_subject)
)
;;
CREATE INDEX ix_users_org_id ON users (org_id)
;;
CREATE UNIQUE INDEX uq_users_org_id ON users (org_id, id)
;;
CREATE TABLE regions (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	name VARCHAR NOT NULL, 
	sort_order INTEGER NOT NULL, 
	is_active BOOLEAN NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now(), 
	PRIMARY KEY (id), 
	CONSTRAINT uq_regions_org_id_id UNIQUE (org_id, id), 
	FOREIGN KEY(org_id) REFERENCES organizations (id)
)
;;
CREATE TABLE specialties (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	name VARCHAR NOT NULL, 
	abbreviation VARCHAR NOT NULL, 
	sort_order INTEGER NOT NULL, 
	is_active BOOLEAN NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now(), 
	vocab_key VARCHAR, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_specialties_org_id_id UNIQUE (org_id, id), 
	FOREIGN KEY(org_id) REFERENCES organizations (id)
)
;;
CREATE UNIQUE INDEX uq_specialties_org_vocab_key ON specialties (org_id, vocab_key) WHERE vocab_key IS NOT NULL
;;
CREATE TABLE insurance_plans (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	name VARCHAR NOT NULL, 
	sort_order INTEGER, 
	insurance_node_id TEXT, 
	hidden BOOLEAN DEFAULT false NOT NULL, 
	added_at TIMESTAMP WITH TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_insurance_plan_org_name UNIQUE (org_id, name), 
	FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT fk_insurance_plans_insurance_node_id FOREIGN KEY(insurance_node_id) REFERENCES insurance_nodes (id)
)
;;
CREATE UNIQUE INDEX uq_insurance_plans_org_insurance_node ON insurance_plans (org_id, insurance_node_id) WHERE insurance_node_id IS NOT NULL
;;
CREATE INDEX ix_insurance_plans_insurance_node_id ON insurance_plans (insurance_node_id)
;;
CREATE TABLE custom_columns (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	name VARCHAR NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_custom_column_org_name UNIQUE (org_id, name), 
	FOREIGN KEY(org_id) REFERENCES organizations (id)
)
;;
CREATE TABLE location_mappings (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	town VARCHAR NOT NULL, 
	region VARCHAR NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_location_org_town UNIQUE (org_id, town), 
	FOREIGN KEY(org_id) REFERENCES organizations (id)
)
;;
CREATE TABLE geo_towns (
	geoid TEXT NOT NULL, 
	state TEXT NOT NULL, 
	name TEXT NOT NULL, 
	display TEXT NOT NULL, 
	label TEXT NOT NULL, 
	kind TEXT NOT NULL, 
	county_id TEXT NOT NULL, 
	PRIMARY KEY (geoid), 
	CONSTRAINT fk_geo_towns_county_id FOREIGN KEY(county_id) REFERENCES geo_counties (id)
)
;;
CREATE INDEX ix_geo_towns_county_id ON geo_towns (county_id)
;;
CREATE TABLE text_flags (
	id SERIAL NOT NULL, 
	org_id VARCHAR, 
	table_name VARCHAR NOT NULL, 
	record_key VARCHAR DEFAULT '' NOT NULL, 
	field VARCHAR NOT NULL, 
	rule VARCHAR NOT NULL, 
	rules VARCHAR DEFAULT '' NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_text_flags_org_id FOREIGN KEY(org_id) REFERENCES organizations (id)
)
;;
CREATE INDEX ix_text_flags_org_id ON text_flags (org_id)
;;
CREATE TABLE directory_groups (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	name VARCHAR NOT NULL, 
	legal_name VARCHAR NOT NULL, 
	kind VARCHAR NOT NULL, 
	website VARCHAR NOT NULL, 
	npi VARCHAR NOT NULL, 
	business_record_id VARCHAR NOT NULL, 
	business_record_state VARCHAR NOT NULL, 
	verified_at TIMESTAMP WITH TIME ZONE, 
	core_source_id INTEGER, 
	touched_at TIMESTAMP WITH TIME ZONE, 
	touched_fields JSONB DEFAULT '{}' NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_directory_groups_org_id_id UNIQUE (org_id, id), 
	CONSTRAINT ck_directory_groups_kind CHECK (kind IN ('health_system', 'independent')), 
	CONSTRAINT fk_directory_groups_org_id FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT ck_directory_groups_name CHECK (name = btrim(name) AND name <> ''), 
	CONSTRAINT ck_directory_groups_legal_name CHECK (legal_name = btrim(legal_name)), 
	CONSTRAINT ck_directory_groups_website_url CHECK (website = '' OR website ~ '^https?://'), 
	CONSTRAINT ck_directory_groups_npi CHECK (npi = '' OR npi ~ '^[0-9]{10}$'), 
	CONSTRAINT ck_directory_groups_touched_fields CHECK (jsonb_typeof(touched_fields) = 'object'), 
	CONSTRAINT ck_directory_groups_business_record_state CHECK (business_record_state = '' OR business_record_state ~ '^[A-Z]{2}$')
)
;;
CREATE UNIQUE INDEX uq_directory_groups_org_core_source ON directory_groups (org_id, core_source_id) WHERE core_source_id IS NOT NULL
;;
CREATE INDEX ix_directory_groups_org_name ON directory_groups (org_id, lower(name))
;;
CREATE UNIQUE INDEX uq_directory_groups_org_business_record ON directory_groups (org_id, business_record_state, business_record_id) WHERE business_record_id <> ''
;;
CREATE TABLE directory_audit (
	id BIGSERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	run_id VARCHAR NOT NULL, 
	entity VARCHAR NOT NULL, 
	entity_id INTEGER, 
	entity_label VARCHAR NOT NULL, 
	field VARCHAR NOT NULL, 
	old_value TEXT NOT NULL, 
	new_value TEXT NOT NULL, 
	sources JSONB DEFAULT '[]' NOT NULL, 
	outcome VARCHAR NOT NULL, 
	reason TEXT NOT NULL, 
	resolution VARCHAR NOT NULL, 
	resolved_at TIMESTAMP WITH TIME ZONE, 
	resolved_by VARCHAR NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_directory_audit_entity CHECK (entity IN ('group', 'practice', 'facility', 'provider', 'office', 'office_provider', 'affiliation', 'provider_tag', 'office_tag', 'facility_tag', 'practice_tag', 'group_tag', 'contact_line', 'license', 'intake')), 
	CONSTRAINT ck_directory_audit_outcome CHECK (outcome IN ('apply', 'exception', 'drop')), 
	CONSTRAINT ck_directory_audit_resolution CHECK (resolution IN ('', 'accepted', 'rejected') AND (resolution = '' OR outcome = 'exception')), 
	CONSTRAINT ck_directory_audit_resolved_at CHECK ((resolution = '') = (resolved_at IS NULL)), 
	CONSTRAINT fk_directory_audit_org_id FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT ck_directory_audit_sources CHECK (jsonb_typeof(sources) = 'array')
)
;;
CREATE INDEX ix_directory_audit_run_id ON directory_audit (run_id)
;;
CREATE INDEX ix_directory_audit_open_exceptions ON directory_audit (org_id, created_at) WHERE outcome = 'exception' AND resolution = ''
;;
CREATE INDEX ix_directory_audit_org_created ON directory_audit (org_id, created_at)
;;
CREATE TABLE core_matches (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	level VARCHAR NOT NULL, 
	row_id INTEGER NOT NULL, 
	core_row_id INTEGER, 
	method VARCHAR DEFAULT '' NOT NULL, 
	confidence VARCHAR NOT NULL, 
	status VARCHAR NOT NULL, 
	matched_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	decided_at TIMESTAMP WITH TIME ZONE, 
	decided_by VARCHAR DEFAULT '' NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_core_matches_org_id_id UNIQUE (org_id, id), 
	CONSTRAINT ck_core_matches_level CHECK (level IN ('office', 'provider')), 
	CONSTRAINT ck_core_matches_confidence CHECK (confidence IN ('high', 'ambiguous', 'none')), 
	CONSTRAINT ck_core_matches_status CHECK (status IN ('proposed', 'ambiguous', 'unmatched', 'applied', 'rejected')), 
	CONSTRAINT fk_core_matches_org_id FOREIGN KEY(org_id) REFERENCES organizations (id)
)
;;
CREATE UNIQUE INDEX uq_core_matches_live_core ON core_matches (org_id, level, core_row_id) WHERE status IN ('proposed', 'applied')
;;
CREATE UNIQUE INDEX uq_core_matches_live_row ON core_matches (org_id, level, row_id) WHERE status IN ('proposed', 'applied')
;;
CREATE TABLE towns (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	name VARCHAR NOT NULL, 
	state VARCHAR NOT NULL, 
	county VARCHAR NOT NULL, 
	region_id INTEGER, 
	geoid TEXT, 
	is_active BOOLEAN NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now(), 
	PRIMARY KEY (id), 
	CONSTRAINT uq_towns_org_id_id UNIQUE (org_id, id), 
	FOREIGN KEY(org_id) REFERENCES organizations (id), 
	FOREIGN KEY(region_id) REFERENCES regions (id), 
	CONSTRAINT fk_towns_geoid FOREIGN KEY(geoid) REFERENCES geo_towns (geoid), 
	CONSTRAINT ck_towns_state CHECK (state = '' OR state ~ '^[A-Z]{2}$'), 
	CONSTRAINT ck_towns_county CHECK (county = btrim(county))
)
;;
CREATE UNIQUE INDEX uq_towns_org_geoid ON towns (org_id, geoid) WHERE geoid IS NOT NULL
;;
CREATE INDEX ix_towns_geoid ON towns (geoid)
;;
CREATE INDEX ix_towns_region ON towns (region_id)
;;
CREATE UNIQUE INDEX uq_towns_org_state_name ON towns (org_id, state, lower(name)) WHERE geoid IS NULL
;;
CREATE TABLE subspecialties (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	name VARCHAR NOT NULL, 
	specialty_id INTEGER, 
	vocab_key VARCHAR, 
	sort_order INTEGER NOT NULL, 
	is_active BOOLEAN NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now(), 
	PRIMARY KEY (id), 
	CONSTRAINT uq_subspecialties_org_id_id UNIQUE (org_id, id), 
	FOREIGN KEY(org_id) REFERENCES organizations (id), 
	FOREIGN KEY(specialty_id) REFERENCES specialties (id)
)
;;
CREATE INDEX ix_subspecialties_specialty ON subspecialties (specialty_id)
;;
CREATE UNIQUE INDEX uq_subspecialties_org_vocab_key ON subspecialties (org_id, vocab_key) WHERE vocab_key IS NOT NULL
;;
CREATE TABLE user_sessions (
	session_id VARCHAR NOT NULL, 
	user_id VARCHAR NOT NULL, 
	org_id VARCHAR NOT NULL, 
	device_kind VARCHAR NOT NULL, 
	signed_in_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	first_seen_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	last_seen_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	network VARCHAR DEFAULT '' NOT NULL, 
	browser VARCHAR DEFAULT '' NOT NULL, 
	ended_at TIMESTAMP WITH TIME ZONE, 
	end_reason VARCHAR, 
	PRIMARY KEY (session_id), 
	CONSTRAINT ck_user_sessions_device_kind CHECK (device_kind IN ('computer', 'phone')), 
	CONSTRAINT ck_user_sessions_end_reason CHECK (end_reason IS NULL OR end_reason IN ('signed_in_elsewhere', 'signed_out', 'idle', 'time_limit')), 
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE, 
	FOREIGN KEY(org_id) REFERENCES organizations (id) ON DELETE CASCADE
)
;;
CREATE INDEX ix_user_sessions_last_seen_at ON user_sessions (last_seen_at)
;;
CREATE INDEX ix_user_sessions_org_id ON user_sessions (org_id)
;;
CREATE INDEX ix_user_sessions_user_kind_live ON user_sessions (user_id, device_kind, ended_at)
;;
CREATE INDEX ix_user_sessions_user_id ON user_sessions (user_id)
;;
CREATE TABLE geo_places (
	id TEXT NOT NULL, 
	state TEXT NOT NULL, 
	key TEXT NOT NULL, 
	name TEXT NOT NULL, 
	card TEXT NOT NULL, 
	kind TEXT NOT NULL, 
	scope TEXT NOT NULL, 
	geoid TEXT NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_geo_places_state_key_geoid UNIQUE (state, key, geoid), 
	CONSTRAINT fk_geo_places_geoid FOREIGN KEY(geoid) REFERENCES geo_towns (geoid)
)
;;
CREATE INDEX ix_geo_places_geoid ON geo_places (geoid)
;;
CREATE TABLE usage_events (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	user_id VARCHAR, 
	event_type VARCHAR NOT NULL, 
	details JSON, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now(), 
	PRIMARY KEY (id), 
	FOREIGN KEY(org_id) REFERENCES organizations (id), 
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE SET NULL
)
;;
CREATE INDEX ix_usage_events_org_created ON usage_events (org_id, created_at)
;;
CREATE INDEX ix_usage_events_user_id ON usage_events (user_id)
;;
CREATE TABLE admin_actions (
	id SERIAL NOT NULL, 
	org_id VARCHAR, 
	target_user_id VARCHAR, 
	target_username VARCHAR NOT NULL, 
	command VARCHAR NOT NULL, 
	action VARCHAR NOT NULL, 
	actor VARCHAR NOT NULL, 
	reason TEXT NOT NULL, 
	outcome VARCHAR NOT NULL, 
	failure VARCHAR, 
	started_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	finished_at TIMESTAMP WITH TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_admin_actions_outcome CHECK (outcome IN ('started', 'completed', 'failed')), 
	FOREIGN KEY(org_id) REFERENCES organizations (id) ON DELETE SET NULL, 
	FOREIGN KEY(target_user_id) REFERENCES users (id) ON DELETE SET NULL
)
;;
CREATE INDEX ix_admin_actions_target_user_id ON admin_actions (target_user_id)
;;
CREATE INDEX ix_admin_actions_org_id ON admin_actions (org_id)
;;
CREATE TABLE saved_filters (
	id SERIAL NOT NULL, 
	user_id VARCHAR NOT NULL, 
	name VARCHAR NOT NULL, 
	filters JSON NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now(), 
	PRIMARY KEY (id), 
	CONSTRAINT uq_saved_filter_user_name UNIQUE (user_id, name), 
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
)
;;
CREATE TABLE notifications (
	id SERIAL NOT NULL, 
	user_id VARCHAR NOT NULL, 
	type VARCHAR NOT NULL, 
	payload JSON NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now(), 
	dismissed_at TIMESTAMP WITH TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
)
;;
CREATE INDEX ix_notifications_user_dismissed ON notifications (user_id, dismissed_at)
;;
CREATE TABLE support_tickets (
	id VARCHAR NOT NULL, 
	org_id VARCHAR NOT NULL, 
	user_id VARCHAR, 
	submitted_by_name VARCHAR, 
	category VARCHAR NOT NULL, 
	subject VARCHAR NOT NULL, 
	status VARCHAR DEFAULT 'open' NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now(), 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now(), 
	escalated_at TIMESTAMP WITH TIME ZONE, 
	escalated_by_id VARCHAR, 
	number INTEGER, 
	team_id VARCHAR, 
	assignee_id VARCHAR, 
	about_kind VARCHAR, 
	about_id VARCHAR, 
	about_version INTEGER, 
	context_route VARCHAR DEFAULT '' NOT NULL, 
	resolved_at TIMESTAMP WITH TIME ZONE, 
	tech_details JSONB, 
	PRIMARY KEY (id), 
	FOREIGN KEY(org_id) REFERENCES organizations (id), 
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE SET NULL, 
	CONSTRAINT fk_support_tickets_escalated_by_id FOREIGN KEY(escalated_by_id) REFERENCES users (id) ON DELETE SET NULL, 
	FOREIGN KEY(assignee_id) REFERENCES users (id)
)
;;
CREATE INDEX ix_support_tickets_org_status ON support_tickets (org_id, status)
;;
CREATE INDEX ix_support_tickets_org_team_status ON support_tickets (org_id, team_id, status)
;;
CREATE INDEX ix_support_tickets_escalated ON support_tickets (org_id, escalated_at DESC) WHERE escalated_at IS NOT NULL
;;
CREATE INDEX ix_support_tickets_user ON support_tickets (user_id)
;;
CREATE INDEX ix_support_tickets_assignee ON support_tickets (assignee_id)
;;
CREATE UNIQUE INDEX uq_support_tickets_org_id ON support_tickets (org_id, id)
;;
CREATE UNIQUE INDEX uq_support_tickets_org_number ON support_tickets (org_id, number) WHERE number IS NOT NULL
;;
CREATE INDEX ix_support_tickets_escalated_by_id ON support_tickets (escalated_by_id)
;;
CREATE TABLE snapshots (
	id VARCHAR NOT NULL, 
	org_id VARCHAR NOT NULL, 
	action VARCHAR NOT NULL, 
	description VARCHAR, 
	created_by VARCHAR, 
	payload JSON NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now(), 
	PRIMARY KEY (id), 
	FOREIGN KEY(org_id) REFERENCES organizations (id), 
	FOREIGN KEY(created_by) REFERENCES users (id) ON DELETE SET NULL
)
;;
CREATE INDEX ix_snapshots_created_by ON snapshots (created_by)
;;
CREATE INDEX ix_snapshots_org_id ON snapshots (org_id)
;;
CREATE TABLE group_aliases (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	group_id INTEGER NOT NULL, 
	alias VARCHAR NOT NULL, 
	kind VARCHAR NOT NULL, 
	in_use_until DATE, 
	source_url VARCHAR NOT NULL, 
	noted_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_group_aliases_group_id FOREIGN KEY(org_id, group_id) REFERENCES directory_groups (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT ck_group_aliases_kind CHECK (kind IN ('former_name', 'also_known_as')), 
	CONSTRAINT fk_group_aliases_org_id FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT ck_group_aliases_alias CHECK (alias = btrim(alias) AND alias <> ''), 
	CONSTRAINT ck_group_aliases_source_url CHECK (source_url = '' OR source_url ~ '^https?://')
)
;;
CREATE UNIQUE INDEX uq_group_aliases_org_group_alias ON group_aliases (org_id, group_id, lower(alias))
;;
CREATE TABLE practices (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	group_id INTEGER NOT NULL, 
	specialty_id INTEGER, 
	name VARCHAR NOT NULL, 
	website VARCHAR NOT NULL, 
	main_phone VARCHAR DEFAULT '' NOT NULL, 
	verified_at TIMESTAMP WITH TIME ZONE, 
	core_source_id INTEGER, 
	touched_at TIMESTAMP WITH TIME ZONE, 
	touched_fields JSONB DEFAULT '{}' NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_practices_group_id FOREIGN KEY(org_id, group_id) REFERENCES directory_groups (org_id, id), 
	CONSTRAINT ck_practices_main_phone CHECK (length(main_phone) <= 40), 
	CONSTRAINT fk_practices_specialty_id FOREIGN KEY(org_id, specialty_id) REFERENCES specialties (org_id, id), 
	CONSTRAINT uq_practices_org_id_id UNIQUE (org_id, id), 
	CONSTRAINT uq_practices_org_group_id UNIQUE (org_id, group_id, id), 
	CONSTRAINT fk_practices_org_id FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT ck_practices_touched_fields CHECK (jsonb_typeof(touched_fields) = 'object'), 
	CONSTRAINT ck_practices_name CHECK (name = btrim(name) AND name <> ''), 
	CONSTRAINT ck_practices_website_url CHECK (website = '' OR website ~ '^https?://')
)
;;
CREATE UNIQUE INDEX uq_practices_org_core_source ON practices (org_id, core_source_id) WHERE core_source_id IS NOT NULL
;;
CREATE INDEX ix_practices_org_specialty ON practices (org_id, specialty_id)
;;
CREATE UNIQUE INDEX uq_practices_org_group_name ON practices (org_id, group_id, lower(name))
;;
CREATE TABLE providers (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	full_name VARCHAR NOT NULL, 
	first_name VARCHAR NOT NULL, 
	last_name VARCHAR NOT NULL, 
	credentials VARCHAR NOT NULL, 
	specialty_id INTEGER, 
	npi VARCHAR NOT NULL, 
	npi_matched_at TIMESTAMP WITH TIME ZONE, 
	npi_source VARCHAR NOT NULL, 
	bio_url VARCHAR NOT NULL, 
	verified_at TIMESTAMP WITH TIME ZONE, 
	core_source_id INTEGER, 
	touched_at TIMESTAMP WITH TIME ZONE, 
	touched_fields JSONB DEFAULT '{}' NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_providers_specialty_id FOREIGN KEY(org_id, specialty_id) REFERENCES specialties (org_id, id), 
	CONSTRAINT uq_providers_org_id_id UNIQUE (org_id, id), 
	CONSTRAINT ck_providers_npi_matched CHECK (npi = '' OR npi_matched_at IS NOT NULL), 
	CONSTRAINT fk_providers_org_id FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT ck_providers_touched_fields CHECK (jsonb_typeof(touched_fields) = 'object'), 
	CONSTRAINT ck_providers_full_name CHECK (full_name = btrim(full_name) AND full_name <> ''), 
	CONSTRAINT ck_providers_npi CHECK (npi = '' OR npi ~ '^[0-9]{10}$'), 
	CONSTRAINT ck_providers_bio_url CHECK (bio_url = '' OR bio_url ~ '^https?://')
)
;;
CREATE UNIQUE INDEX uq_providers_org_core_source ON providers (org_id, core_source_id) WHERE core_source_id IS NOT NULL
;;
CREATE INDEX ix_providers_org_specialty ON providers (org_id, specialty_id)
;;
CREATE UNIQUE INDEX uq_providers_org_npi ON providers (org_id, npi) WHERE npi <> ''
;;
CREATE TABLE teams (
	id VARCHAR NOT NULL, 
	org_id VARCHAR NOT NULL, 
	kind VARCHAR NOT NULL, 
	name VARCHAR DEFAULT '' NOT NULL, 
	description VARCHAR DEFAULT '' NOT NULL, 
	ceiling VARCHAR, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	created_by_id VARCHAR, 
	archived_at TIMESTAMP WITH TIME ZONE, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_teams_org_id UNIQUE (org_id, id), 
	CONSTRAINT uq_teams_org_id_kind UNIQUE (org_id, id, kind), 
	CONSTRAINT ck_teams_kind CHECK (kind IN ('team', 'all_staff', 'master_triage')), 
	CONSTRAINT ck_teams_ceiling CHECK ((kind = 'master_triage' AND ceiling IS NULL) OR (kind IN ('team', 'all_staff') AND ceiling IN ('lite', 'staff', 'steward'))), 
	CONSTRAINT ck_teams_triage_never_archived CHECK (kind <> 'master_triage' OR archived_at IS NULL), 
	CONSTRAINT ck_teams_name_length CHECK (length(name) <= 60), 
	CONSTRAINT ck_teams_description_length CHECK (length(description) <= 200), 
	FOREIGN KEY(org_id) REFERENCES organizations (id), 
	FOREIGN KEY(created_by_id) REFERENCES users (id)
)
;;
CREATE UNIQUE INDEX uq_teams_one_all_staff ON teams (org_id) WHERE kind = 'all_staff'
;;
CREATE INDEX ix_teams_created_by_id ON teams (created_by_id)
;;
CREATE UNIQUE INDEX uq_teams_name ON teams (org_id, lower(name)) WHERE archived_at IS NULL AND name <> ''
;;
CREATE UNIQUE INDEX uq_teams_one_triage ON teams (org_id) WHERE kind = 'master_triage'
;;
CREATE TABLE practice_specialties (
	org_id VARCHAR NOT NULL, 
	practice_id INTEGER NOT NULL, 
	specialty_id INTEGER NOT NULL, 
	is_main BOOLEAN DEFAULT false NOT NULL, 
	position SMALLINT DEFAULT 0 NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	ended_at TIMESTAMP WITH TIME ZONE, 
	PRIMARY KEY (org_id, practice_id, specialty_id), 
	CONSTRAINT fk_practice_specialties_practice_id FOREIGN KEY(org_id, practice_id) REFERENCES practices (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_practice_specialties_specialty_id FOREIGN KEY(org_id, specialty_id) REFERENCES specialties (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT ck_practice_specialties_position CHECK (position >= 0), 
	CONSTRAINT ck_practice_specialties_ended_not_main CHECK (ended_at IS NULL OR NOT is_main), 
	CONSTRAINT fk_practice_specialties_org_id FOREIGN KEY(org_id) REFERENCES organizations (id)
)
;;
CREATE INDEX ix_practice_specialties_org_specialty ON practice_specialties (org_id, specialty_id)
;;
CREATE UNIQUE INDEX uq_practice_specialties_one_main ON practice_specialties (org_id, practice_id) WHERE is_main
;;
CREATE TABLE provider_specialties (
	org_id VARCHAR NOT NULL, 
	provider_id INTEGER NOT NULL, 
	specialty_id INTEGER NOT NULL, 
	is_main BOOLEAN DEFAULT false NOT NULL, 
	position SMALLINT DEFAULT 0 NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	ended_at TIMESTAMP WITH TIME ZONE, 
	PRIMARY KEY (org_id, provider_id, specialty_id), 
	CONSTRAINT fk_provider_specialties_provider_id FOREIGN KEY(org_id, provider_id) REFERENCES providers (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_provider_specialties_specialty_id FOREIGN KEY(org_id, specialty_id) REFERENCES specialties (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT ck_provider_specialties_position CHECK (position >= 0), 
	CONSTRAINT ck_provider_specialties_ended_not_main CHECK (ended_at IS NULL OR NOT is_main), 
	CONSTRAINT fk_provider_specialties_org_id FOREIGN KEY(org_id) REFERENCES organizations (id)
)
;;
CREATE UNIQUE INDEX uq_provider_specialties_one_main ON provider_specialties (org_id, provider_id) WHERE is_main
;;
CREATE INDEX ix_provider_specialties_org_specialty ON provider_specialties (org_id, specialty_id)
;;
CREATE TABLE subspecialty_specialties (
	org_id VARCHAR NOT NULL, 
	subspecialty_id INTEGER NOT NULL, 
	specialty_id INTEGER NOT NULL, 
	is_main BOOLEAN DEFAULT false NOT NULL, 
	position SMALLINT DEFAULT 0 NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	ended_at TIMESTAMP WITH TIME ZONE, 
	PRIMARY KEY (org_id, subspecialty_id, specialty_id), 
	CONSTRAINT fk_subspecialty_specialties_subspecialty_id FOREIGN KEY(org_id, subspecialty_id) REFERENCES subspecialties (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_subspecialty_specialties_specialty_id FOREIGN KEY(org_id, specialty_id) REFERENCES specialties (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT ck_subspecialty_specialties_position CHECK (position >= 0), 
	CONSTRAINT ck_subspecialty_specialties_ended_not_main CHECK (ended_at IS NULL OR NOT is_main), 
	CONSTRAINT fk_subspecialty_specialties_org_id FOREIGN KEY(org_id) REFERENCES organizations (id)
)
;;
CREATE UNIQUE INDEX uq_subspecialty_specialties_one_main ON subspecialty_specialties (org_id, subspecialty_id) WHERE is_main
;;
CREATE INDEX ix_subspecialty_specialties_org_specialty ON subspecialty_specialties (org_id, specialty_id)
;;
CREATE TABLE region_towns (
	org_id TEXT NOT NULL, 
	region_id INTEGER NOT NULL, 
	town_id INTEGER NOT NULL, 
	PRIMARY KEY (region_id, town_id), 
	CONSTRAINT fk_region_towns_region FOREIGN KEY(org_id, region_id) REFERENCES regions (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_region_towns_town FOREIGN KEY(org_id, town_id) REFERENCES towns (org_id, id)
)
;;
CREATE INDEX ix_region_towns_org_town ON region_towns (org_id, town_id)
;;
CREATE INDEX ix_region_towns_org_region ON region_towns (org_id, region_id)
;;
CREATE TABLE ticket_messages (
	id SERIAL NOT NULL, 
	ticket_id VARCHAR NOT NULL, 
	author_id VARCHAR, 
	author_name VARCHAR, 
	body TEXT NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now(), 
	kind VARCHAR DEFAULT 'reply' NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(ticket_id) REFERENCES support_tickets (id) ON DELETE CASCADE, 
	FOREIGN KEY(author_id) REFERENCES users (id) ON DELETE SET NULL, 
	CONSTRAINT ck_ticket_messages_kind CHECK (kind IN ('reply', 'note'))
)
;;
CREATE INDEX ix_ticket_messages_author_id ON ticket_messages (author_id)
;;
CREATE INDEX ix_ticket_messages_ticket ON ticket_messages (ticket_id)
;;
CREATE TABLE facilities (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	group_id INTEGER NOT NULL, 
	name VARCHAR NOT NULL, 
	kind VARCHAR NOT NULL, 
	address_line VARCHAR NOT NULL, 
	town_id INTEGER, 
	state VARCHAR NOT NULL, 
	postal_code VARCHAR NOT NULL, 
	website VARCHAR NOT NULL, 
	npi VARCHAR NOT NULL, 
	verified_at TIMESTAMP WITH TIME ZONE, 
	core_source_id INTEGER, 
	touched_at TIMESTAMP WITH TIME ZONE, 
	touched_fields JSONB DEFAULT '{}' NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_facilities_group_id FOREIGN KEY(org_id, group_id) REFERENCES directory_groups (org_id, id), 
	CONSTRAINT fk_facilities_town_id FOREIGN KEY(org_id, town_id) REFERENCES towns (org_id, id), 
	CONSTRAINT uq_facilities_org_id_id UNIQUE (org_id, id), 
	CONSTRAINT uq_facilities_org_group_id UNIQUE (org_id, group_id, id), 
	CONSTRAINT ck_facilities_named_or_addressed CHECK (name <> '' OR address_line <> ''), 
	CONSTRAINT ck_facilities_kind CHECK (kind IN ('site', 'hospital')), 
	CONSTRAINT fk_facilities_org_id FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT ck_facilities_touched_fields CHECK (jsonb_typeof(touched_fields) = 'object'), 
	CONSTRAINT ck_facilities_name CHECK (name = btrim(name)), 
	CONSTRAINT ck_facilities_state CHECK (state = '' OR state ~ '^[A-Z]{2}$'), 
	CONSTRAINT ck_facilities_postal_code CHECK (postal_code = '' OR postal_code ~ '^[0-9]{5}(-[0-9]{4})?$'), 
	CONSTRAINT ck_facilities_website_url CHECK (website = '' OR website ~ '^https?://'), 
	CONSTRAINT ck_facilities_npi CHECK (npi = '' OR npi ~ '^[0-9]{10}$')
)
;;
CREATE UNIQUE INDEX uq_facilities_org_core_source ON facilities (org_id, core_source_id) WHERE core_source_id IS NOT NULL
;;
CREATE INDEX ix_facilities_org_town ON facilities (org_id, town_id)
;;
CREATE TABLE provider_licenses (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	provider_id INTEGER NOT NULL, 
	state VARCHAR NOT NULL, 
	number VARCHAR NOT NULL, 
	status VARCHAR NOT NULL, 
	checked_at TIMESTAMP WITH TIME ZONE, 
	source_url VARCHAR NOT NULL, 
	source_class VARCHAR NOT NULL, 
	verified_at TIMESTAMP WITH TIME ZONE, 
	core_source_id INTEGER, 
	touched_at TIMESTAMP WITH TIME ZONE, 
	touched_fields JSONB DEFAULT '{}' NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_provider_licenses_provider_id FOREIGN KEY(org_id, provider_id) REFERENCES providers (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT ck_provider_licenses_status CHECK (status IN ('', 'active', 'inactive')), 
	CONSTRAINT ck_provider_licenses_source_class CHECK (source_class = '' OR source_class IN ('official-site', 'health-system', 'government', 'org-social', 'news', 'business-record')), 
	CONSTRAINT fk_provider_licenses_org_id FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT ck_provider_licenses_state CHECK (state ~ '^[A-Z]{2}$'), 
	CONSTRAINT ck_provider_licenses_number CHECK (number = btrim(number) AND number <> ''), 
	CONSTRAINT ck_provider_licenses_touched_fields CHECK (jsonb_typeof(touched_fields) = 'object'), 
	CONSTRAINT ck_provider_licenses_source_url CHECK (source_url = '' OR source_url ~ '^https?://')
)
;;
CREATE UNIQUE INDEX uq_provider_licenses_org_core_source ON provider_licenses (org_id, core_source_id) WHERE core_source_id IS NOT NULL
;;
CREATE UNIQUE INDEX uq_provider_licenses_identity ON provider_licenses (org_id, provider_id, state, number)
;;
CREATE TABLE tags (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	tag_type VARCHAR NOT NULL, 
	name VARCHAR NOT NULL, 
	abbreviation VARCHAR NOT NULL, 
	subspecialty_id INTEGER, 
	sort_order INTEGER NOT NULL, 
	is_active BOOLEAN NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	vocab_key VARCHAR, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_tags_subspecialty_id FOREIGN KEY(org_id, subspecialty_id) REFERENCES subspecialties (org_id, id), 
	CONSTRAINT uq_tags_org_id_id UNIQUE (org_id, id), 
	CONSTRAINT ck_tags_tag_type CHECK (tag_type IN ('subspecialty', 'procedure', 'condition', 'test', 'service')), 
	CONSTRAINT ck_tags_subspecialty_link CHECK (subspecialty_id IS NULL OR tag_type = 'subspecialty'), 
	CONSTRAINT fk_tags_org_id FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT ck_tags_name CHECK (name = btrim(name) AND name <> ''), 
	CONSTRAINT ck_tags_abbreviation CHECK (abbreviation = btrim(abbreviation))
)
;;
CREATE INDEX ix_tags_org_subspecialty ON tags (org_id, subspecialty_id)
;;
CREATE UNIQUE INDEX uq_tags_org_vocab_key ON tags (org_id, vocab_key) WHERE vocab_key IS NOT NULL
;;
CREATE UNIQUE INDEX uq_tags_org_type_name ON tags (org_id, tag_type, lower(name))
;;
CREATE TABLE team_members (
	org_id VARCHAR NOT NULL, 
	team_id VARCHAR NOT NULL, 
	user_id VARCHAR NOT NULL, 
	team_kind VARCHAR DEFAULT 'team' NOT NULL, 
	is_lead BOOLEAN DEFAULT 'false' NOT NULL, 
	added_at TIMESTAMP WITH TIME ZONE, 
	added_by_id VARCHAR, 
	PRIMARY KEY (team_id, user_id), 
	CONSTRAINT fk_team_members_team FOREIGN KEY(org_id, team_id, team_kind) REFERENCES teams (org_id, id, kind), 
	CONSTRAINT fk_team_members_user FOREIGN KEY(org_id, user_id) REFERENCES users (org_id, id), 
	CONSTRAINT ck_team_members_kind CHECK (team_kind IN ('team', 'all_staff')), 
	FOREIGN KEY(added_by_id) REFERENCES users (id)
)
;;
CREATE INDEX ix_team_members_added_by_id ON team_members (added_by_id)
;;
CREATE INDEX ix_team_members_org_user ON team_members (org_id, user_id)
;;
CREATE INDEX ix_team_members_org_team_kind ON team_members (org_id, team_id, team_kind)
;;
CREATE INDEX ix_team_members_user_id ON team_members (user_id)
;;
CREATE TABLE ticket_routes (
	org_id VARCHAR NOT NULL, 
	category VARCHAR NOT NULL, 
	team_id VARCHAR NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE, 
	updated_by_id VARCHAR, 
	PRIMARY KEY (org_id, category), 
	CONSTRAINT fk_ticket_routes_team FOREIGN KEY(org_id, team_id) REFERENCES teams (org_id, id), 
	CONSTRAINT ck_ticket_routes_category CHECK (category IN ('data_problem', 'question', 'prior_auth'))
)
;;
CREATE INDEX ix_ticket_routes_org_team ON ticket_routes (org_id, team_id)
;;
CREATE TABLE ticket_events (
	id BIGSERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	ticket_id VARCHAR NOT NULL, 
	type VARCHAR NOT NULL, 
	actor_kind VARCHAR NOT NULL, 
	actor_id VARCHAR, 
	from_team_id VARCHAR, 
	to_team_id VARCHAR, 
	subject_user_id VARCHAR, 
	actor_name VARCHAR, 
	subject_user_name VARCHAR, 
	from_value VARCHAR, 
	to_value VARCHAR, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_ticket_events_ticket FOREIGN KEY(org_id, ticket_id) REFERENCES support_tickets (org_id, id), 
	CONSTRAINT ck_ticket_events_type CHECK (type IN ('created', 'routed', 'taken', 'assigned', 'released', 'moved', 'sent_to_triage', 'asked_raiser', 'resolved', 'reopened', 'withdrawn', 'raiser_gone', 'category_changed', 'sent_to_vendor', 'vendor_withdrawn', 'text_removed', 'migrated', 'vendor_received')), 
	CONSTRAINT ck_ticket_events_actor_kind CHECK (actor_kind IN ('person', 'system'))
)
;;
CREATE INDEX ix_ticket_events_ticket ON ticket_events (ticket_id, id)
;;
CREATE INDEX ix_ticket_events_org_ticket ON ticket_events (org_id, ticket_id)
;;
CREATE TABLE vendor_requests (
	id VARCHAR NOT NULL, 
	org_id VARCHAR NOT NULL, 
	ticket_id VARCHAR NOT NULL, 
	ticket_number INTEGER NOT NULL, 
	category VARCHAR NOT NULL, 
	ticket_state VARCHAR NOT NULL, 
	sent_by_id VARCHAR, 
	sent_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	status VARCHAR DEFAULT 'sent' NOT NULL, 
	owner_note VARCHAR DEFAULT '' NOT NULL, 
	answered_at TIMESTAMP WITH TIME ZONE, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	closed_at TIMESTAMP WITH TIME ZONE, 
	masters_seen_at TIMESTAMP WITH TIME ZONE, 
	raiser_seen_at TIMESTAMP WITH TIME ZONE, 
	addition_kind VARCHAR, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_vendor_requests_ticket FOREIGN KEY(org_id, ticket_id) REFERENCES support_tickets (org_id, id), 
	CONSTRAINT ck_vendor_requests_addition_kind CHECK (addition_kind IS NULL OR addition_kind IN ('insurer', 'specialty', 'town')), 
	CONSTRAINT ck_vendor_requests_state CHECK (ticket_state IN ('open', 'resolved')), 
	CONSTRAINT ck_vendor_requests_status CHECK (status IN ('sent', 'received', 'working', 'need_detail', 'fixed', 'not_planned', 'withdrawn')), 
	CONSTRAINT ck_vendor_requests_owner_note_length CHECK (length(owner_note) <= 280)
)
;;
CREATE UNIQUE INDEX uq_vendor_requests_open_ticket ON vendor_requests (ticket_id) WHERE closed_at IS NULL
;;
CREATE INDEX ix_vendor_requests_closed_sent ON vendor_requests (closed_at, sent_at)
;;
CREATE INDEX ix_vendor_requests_org_ticket ON vendor_requests (org_id, ticket_id)
;;
CREATE TABLE offices (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	provider_name VARCHAR NOT NULL, 
	specialty VARCHAR, 
	subspecialty VARCHAR, 
	location VARCHAR, 
	region VARCHAR, 
	phone VARCHAR, 
	fax VARCHAR, 
	new_patients status DEFAULT 'unknown', 
	pedi status DEFAULT 'unknown', 
	spanish status DEFAULT 'unknown', 
	booking_delay VARCHAR, 
	notes TEXT, 
	website VARCHAR NOT NULL, 
	is_closed BOOLEAN NOT NULL, 
	insurance_coverage VARCHAR DEFAULT '' NOT NULL, 
	insurance_coverage_reason VARCHAR DEFAULT '' NOT NULL, 
	specialty_id INTEGER, 
	town_id INTEGER, 
	address_line VARCHAR NOT NULL, 
	postal_code VARCHAR NOT NULL, 
	site_label VARCHAR NOT NULL, 
	place_alias_id TEXT, 
	lat FLOAT, 
	lon FLOAT, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now(), 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now(), 
	verified_at TIMESTAMP WITH TIME ZONE, 
	verified_by_id VARCHAR, 
	group_id INTEGER, 
	practice_id INTEGER, 
	facility_id INTEGER, 
	core_source_id INTEGER, 
	source_ref VARCHAR, 
	touched_at TIMESTAMP WITH TIME ZONE, 
	touched_fields JSONB DEFAULT '{}' NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_offices_lat_range CHECK (lat IS NULL OR (lat >= -90 AND lat <= 90)), 
	CONSTRAINT ck_offices_lon_range CHECK (lon IS NULL OR (lon >= -180 AND lon <= 180)), 
	CONSTRAINT ck_offices_point_pair CHECK ((lat IS NULL) = (lon IS NULL)), 
	CONSTRAINT uq_offices_org_id_id UNIQUE (org_id, id), 
	CONSTRAINT fk_offices_group_id FOREIGN KEY(org_id, group_id) REFERENCES directory_groups (org_id, id) DEFERRABLE INITIALLY IMMEDIATE, 
	CONSTRAINT fk_offices_practice_id FOREIGN KEY(org_id, group_id, practice_id) REFERENCES practices (org_id, group_id, id) DEFERRABLE INITIALLY IMMEDIATE, 
	CONSTRAINT fk_offices_facility_id FOREIGN KEY(org_id, group_id, facility_id) REFERENCES facilities (org_id, group_id, id) DEFERRABLE INITIALLY IMMEDIATE, 
	CONSTRAINT ck_offices_links_need_group CHECK (group_id IS NOT NULL OR (practice_id IS NULL AND facility_id IS NULL)), 
	CONSTRAINT ck_offices_insurance_coverage CHECK (insurance_coverage IN ('', 'complete', 'partial', 'none')), 
	CONSTRAINT ck_offices_insurance_coverage_reason CHECK (length(insurance_coverage_reason) <= 200), 
	FOREIGN KEY(org_id) REFERENCES organizations (id), 
	FOREIGN KEY(specialty_id) REFERENCES specialties (id), 
	FOREIGN KEY(town_id) REFERENCES towns (id), 
	CONSTRAINT fk_offices_place_alias_id FOREIGN KEY(place_alias_id) REFERENCES geo_places (id), 
	FOREIGN KEY(verified_by_id) REFERENCES users (id) ON DELETE SET NULL, 
	CONSTRAINT ck_offices_provider_name CHECK (provider_name = btrim(provider_name) AND provider_name <> ''), 
	CONSTRAINT ck_offices_postal_code CHECK (postal_code = '' OR postal_code ~ '^[0-9]{5}(-[0-9]{4})?$'), 
	CONSTRAINT ck_offices_touched_fields CHECK (jsonb_typeof(touched_fields) = 'object')
)
;;
CREATE INDEX ix_offices_town_id ON offices (town_id)
;;
CREATE INDEX ix_offices_org_name ON offices (org_id, provider_name)
;;
CREATE INDEX ix_offices_org_point ON offices (org_id, lat, lon) WHERE lat IS NOT NULL
;;
CREATE INDEX ix_offices_org_group_practice ON offices (org_id, group_id, practice_id)
;;
CREATE INDEX ix_offices_org_closed ON offices (org_id, is_closed)
;;
CREATE INDEX ix_offices_specialty_id ON offices (specialty_id)
;;
CREATE INDEX ix_offices_org_specialty ON offices (org_id, specialty_id)
;;
CREATE INDEX ix_offices_org_town ON offices (org_id, town_id)
;;
CREATE UNIQUE INDEX uq_offices_org_core_source ON offices (org_id, core_source_id) WHERE core_source_id IS NOT NULL
;;
CREATE UNIQUE INDEX uq_offices_org_source_ref ON offices (org_id, source_ref) WHERE source_ref IS NOT NULL
;;
CREATE INDEX ix_offices_place_alias_id ON offices (place_alias_id)
;;
CREATE INDEX ix_offices_org_group_facility ON offices (org_id, group_id, facility_id)
;;
CREATE INDEX ix_offices_verified_by_id ON offices (verified_by_id)
;;
CREATE INDEX ix_offices_org_verified_at ON offices (org_id, verified_at)
;;
CREATE TABLE provider_affiliations (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	provider_id INTEGER NOT NULL, 
	kind VARCHAR NOT NULL, 
	group_id INTEGER, 
	facility_id INTEGER, 
	name VARCHAR NOT NULL, 
	source_url VARCHAR NOT NULL, 
	source_class VARCHAR NOT NULL, 
	retrieved_at TIMESTAMP WITH TIME ZONE, 
	verified_at TIMESTAMP WITH TIME ZONE, 
	core_source_id INTEGER, 
	touched_at TIMESTAMP WITH TIME ZONE, 
	touched_fields JSONB DEFAULT '{}' NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_provider_affiliations_provider_id FOREIGN KEY(org_id, provider_id) REFERENCES providers (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_provider_affiliations_group_id FOREIGN KEY(org_id, group_id) REFERENCES directory_groups (org_id, id), 
	CONSTRAINT fk_provider_affiliations_facility_id FOREIGN KEY(org_id, facility_id) REFERENCES facilities (org_id, id), 
	CONSTRAINT ck_provider_affiliations_kind CHECK (kind IN ('health_system', 'hospital_privileges')), 
	CONSTRAINT ck_provider_affiliations_target CHECK ((kind = 'health_system' AND facility_id IS NULL AND (group_id IS NOT NULL OR name <> '')) OR (kind = 'hospital_privileges' AND group_id IS NULL AND (facility_id IS NOT NULL OR name <> ''))), 
	CONSTRAINT ck_provider_affiliations_source_class CHECK (source_class = '' OR source_class IN ('official-site', 'health-system', 'government', 'org-social', 'news', 'business-record')), 
	CONSTRAINT fk_provider_affiliations_org_id FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT ck_provider_affiliations_name CHECK (name = btrim(name)), 
	CONSTRAINT ck_provider_affiliations_touched_fields CHECK (jsonb_typeof(touched_fields) = 'object'), 
	CONSTRAINT ck_provider_affiliations_source_url CHECK (source_url = '' OR source_url ~ '^https?://')
)
;;
CREATE INDEX ix_provider_affiliations_org_facility ON provider_affiliations (org_id, facility_id)
;;
CREATE UNIQUE INDEX uq_provider_affiliations_identity ON provider_affiliations (org_id, provider_id, kind, coalesce(group_id, 0), coalesce(facility_id, 0), lower(name))
;;
CREATE UNIQUE INDEX uq_provider_affiliations_org_core_source ON provider_affiliations (org_id, core_source_id) WHERE core_source_id IS NOT NULL
;;
CREATE INDEX ix_provider_affiliations_org_group ON provider_affiliations (org_id, group_id)
;;
CREATE TABLE provider_tags (
	org_id VARCHAR NOT NULL, 
	provider_id INTEGER NOT NULL, 
	tag_id INTEGER NOT NULL, 
	source_url VARCHAR NOT NULL, 
	source_class VARCHAR NOT NULL, 
	retrieved_at TIMESTAMP WITH TIME ZONE, 
	verified_at TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (org_id, provider_id, tag_id), 
	CONSTRAINT fk_provider_tags_provider_id FOREIGN KEY(org_id, provider_id) REFERENCES providers (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_provider_tags_tag_id FOREIGN KEY(org_id, tag_id) REFERENCES tags (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT ck_provider_tags_source_class CHECK (source_class = '' OR source_class IN ('official-site', 'health-system', 'government', 'org-social', 'news', 'business-record')), 
	CONSTRAINT fk_provider_tags_org_id FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT ck_provider_tags_source_url CHECK (source_url = '' OR source_url ~ '^https?://')
)
;;
CREATE INDEX ix_provider_tags_org_tag ON provider_tags (org_id, tag_id)
;;
CREATE TABLE facility_tags (
	org_id VARCHAR NOT NULL, 
	facility_id INTEGER NOT NULL, 
	tag_id INTEGER NOT NULL, 
	source_url VARCHAR NOT NULL, 
	source_class VARCHAR NOT NULL, 
	retrieved_at TIMESTAMP WITH TIME ZONE, 
	verified_at TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (org_id, facility_id, tag_id), 
	CONSTRAINT fk_facility_tags_facility_id FOREIGN KEY(org_id, facility_id) REFERENCES facilities (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_facility_tags_tag_id FOREIGN KEY(org_id, tag_id) REFERENCES tags (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT ck_facility_tags_source_class CHECK (source_class = '' OR source_class IN ('official-site', 'health-system', 'government', 'org-social', 'news', 'business-record')), 
	CONSTRAINT fk_facility_tags_org_id FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT ck_facility_tags_source_url CHECK (source_url = '' OR source_url ~ '^https?://')
)
;;
CREATE INDEX ix_facility_tags_org_tag ON facility_tags (org_id, tag_id)
;;
CREATE TABLE practice_tags (
	org_id VARCHAR NOT NULL, 
	practice_id INTEGER NOT NULL, 
	tag_id INTEGER NOT NULL, 
	source_url VARCHAR NOT NULL, 
	source_class VARCHAR NOT NULL, 
	retrieved_at TIMESTAMP WITH TIME ZONE, 
	verified_at TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (org_id, practice_id, tag_id), 
	CONSTRAINT fk_practice_tags_practice_id FOREIGN KEY(org_id, practice_id) REFERENCES practices (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_practice_tags_tag_id FOREIGN KEY(org_id, tag_id) REFERENCES tags (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT ck_practice_tags_source_class CHECK (source_class = '' OR source_class IN ('official-site', 'health-system', 'government', 'org-social', 'news', 'business-record')), 
	CONSTRAINT fk_practice_tags_org_id FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT ck_practice_tags_source_url CHECK (source_url = '' OR source_url ~ '^https?://')
)
;;
CREATE INDEX ix_practice_tags_org_tag ON practice_tags (org_id, tag_id)
;;
CREATE TABLE group_tags (
	org_id VARCHAR NOT NULL, 
	group_id INTEGER NOT NULL, 
	tag_id INTEGER NOT NULL, 
	source_url VARCHAR NOT NULL, 
	source_class VARCHAR NOT NULL, 
	retrieved_at TIMESTAMP WITH TIME ZONE, 
	verified_at TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (org_id, group_id, tag_id), 
	CONSTRAINT fk_group_tags_group_id FOREIGN KEY(org_id, group_id) REFERENCES directory_groups (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_group_tags_tag_id FOREIGN KEY(org_id, tag_id) REFERENCES tags (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT ck_group_tags_source_class CHECK (source_class = '' OR source_class IN ('official-site', 'health-system', 'government', 'org-social', 'news', 'business-record')), 
	CONSTRAINT fk_group_tags_org_id FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT ck_group_tags_source_url CHECK (source_url = '' OR source_url ~ '^https?://')
)
;;
CREATE INDEX ix_group_tags_org_tag ON group_tags (org_id, tag_id)
;;
CREATE TABLE office_subspecialties (
	office_id INTEGER NOT NULL, 
	subspecialty_id INTEGER NOT NULL, 
	PRIMARY KEY (office_id, subspecialty_id), 
	FOREIGN KEY(office_id) REFERENCES offices (id) ON DELETE CASCADE, 
	FOREIGN KEY(subspecialty_id) REFERENCES subspecialties (id) ON DELETE CASCADE
)
;;
CREATE INDEX ix_office_subspecialties_sub ON office_subspecialties (subspecialty_id)
;;
CREATE TABLE office_specialties (
	org_id VARCHAR NOT NULL, 
	office_id INTEGER NOT NULL, 
	specialty_id INTEGER NOT NULL, 
	is_main BOOLEAN DEFAULT false NOT NULL, 
	position SMALLINT DEFAULT 0 NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	ended_at TIMESTAMP WITH TIME ZONE, 
	PRIMARY KEY (org_id, office_id, specialty_id), 
	CONSTRAINT fk_office_specialties_office_id FOREIGN KEY(org_id, office_id) REFERENCES offices (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_office_specialties_specialty_id FOREIGN KEY(org_id, specialty_id) REFERENCES specialties (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT ck_office_specialties_position CHECK (position >= 0), 
	CONSTRAINT ck_office_specialties_ended_not_main CHECK (ended_at IS NULL OR NOT is_main), 
	CONSTRAINT fk_office_specialties_org_id FOREIGN KEY(org_id) REFERENCES organizations (id)
)
;;
CREATE UNIQUE INDEX uq_office_specialties_one_main ON office_specialties (org_id, office_id) WHERE is_main
;;
CREATE INDEX ix_office_specialties_org_specialty ON office_specialties (org_id, specialty_id)
;;
CREATE TABLE office_closures (
	office_id INTEGER NOT NULL, 
	closed_on DATE, 
	reason TEXT NOT NULL, 
	successor_office_id INTEGER, 
	recorded_by_id VARCHAR, 
	recorded_at TIMESTAMP WITH TIME ZONE DEFAULT now(), 
	notes TEXT NOT NULL, 
	PRIMARY KEY (office_id), 
	FOREIGN KEY(office_id) REFERENCES offices (id) ON DELETE CASCADE, 
	FOREIGN KEY(successor_office_id) REFERENCES offices (id), 
	FOREIGN KEY(recorded_by_id) REFERENCES users (id) ON DELETE SET NULL, 
	CONSTRAINT ck_closure_date_not_future CHECK (closed_on IS NULL OR closed_on <= current_date)
)
;;
CREATE INDEX ix_office_closures_recorded_by_id ON office_closures (recorded_by_id)
;;
CREATE INDEX ix_office_closures_successor_office_id ON office_closures (successor_office_id)
;;
CREATE TABLE office_insurance_status (
	office_id INTEGER NOT NULL, 
	plan_id INTEGER NOT NULL, 
	status status NOT NULL, 
	verified_at DATE, 
	PRIMARY KEY (office_id, plan_id), 
	FOREIGN KEY(office_id) REFERENCES offices (id), 
	FOREIGN KEY(plan_id) REFERENCES insurance_plans (id)
)
;;
CREATE INDEX ix_ois_plan_status ON office_insurance_status (plan_id, status)
;;
CREATE TABLE office_insurance_node_answers (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	office_id INTEGER NOT NULL, 
	node_id TEXT NOT NULL, 
	status TEXT NOT NULL, 
	verified_at DATE, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_office_insurance_node_answers_office_id FOREIGN KEY(org_id, office_id) REFERENCES offices (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT uq_office_insurance_node_answers_office_node UNIQUE (office_id, node_id), 
	CONSTRAINT ck_office_insurance_node_answers_status CHECK (status IN ('accepted', 'declined', 'unknown')), 
	CONSTRAINT fk_office_insurance_node_answers_org_id FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT fk_office_insurance_node_answers_node_id FOREIGN KEY(node_id) REFERENCES insurance_nodes (id)
)
;;
CREATE INDEX ix_office_insurance_node_answers_node_id ON office_insurance_node_answers (node_id)
;;
CREATE INDEX ix_office_insurance_node_answers_org_office ON office_insurance_node_answers (org_id, office_id)
;;
CREATE TABLE office_custom_values (
	office_id INTEGER NOT NULL, 
	column_id INTEGER NOT NULL, 
	value TEXT, 
	PRIMARY KEY (office_id, column_id), 
	FOREIGN KEY(office_id) REFERENCES offices (id), 
	FOREIGN KEY(column_id) REFERENCES custom_columns (id)
)
;;
CREATE INDEX ix_office_custom_values_column_id ON office_custom_values (column_id)
;;
CREATE TABLE change_requests (
	id VARCHAR NOT NULL, 
	org_id VARCHAR NOT NULL, 
	submitted_by VARCHAR, 
	change_type VARCHAR NOT NULL, 
	office_id INTEGER, 
	office_ids JSON, 
	payload JSON NOT NULL, 
	changes_summary TEXT, 
	rejection_reason TEXT DEFAULT '' NOT NULL, 
	status VARCHAR NOT NULL, 
	processed_by VARCHAR, 
	processed_at TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now(), 
	PRIMARY KEY (id), 
	FOREIGN KEY(org_id) REFERENCES organizations (id), 
	FOREIGN KEY(submitted_by) REFERENCES users (id) ON DELETE SET NULL, 
	FOREIGN KEY(office_id) REFERENCES offices (id), 
	FOREIGN KEY(processed_by) REFERENCES users (id) ON DELETE SET NULL
)
;;
CREATE INDEX ix_change_requests_org_id ON change_requests (org_id)
;;
CREATE INDEX ix_change_requests_processed_by ON change_requests (processed_by)
;;
CREATE INDEX ix_change_requests_submitted_by ON change_requests (submitted_by)
;;
CREATE INDEX ix_change_requests_office_id ON change_requests (office_id)
;;
CREATE TABLE personal_notes (
	id SERIAL NOT NULL, 
	user_id VARCHAR NOT NULL, 
	office_id INTEGER NOT NULL, 
	text TEXT NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now(), 
	updated_at TIMESTAMP WITH TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE, 
	FOREIGN KEY(office_id) REFERENCES offices (id)
)
;;
CREATE INDEX ix_personal_notes_user_id ON personal_notes (user_id)
;;
CREATE INDEX ix_personal_notes_office_id ON personal_notes (office_id)
;;
CREATE TABLE office_aliases (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	office_id INTEGER NOT NULL, 
	alias VARCHAR NOT NULL, 
	kind VARCHAR DEFAULT 'former_name' NOT NULL, 
	noted_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	source VARCHAR DEFAULT '' NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_office_aliases_office_id FOREIGN KEY(org_id, office_id) REFERENCES offices (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT uq_office_aliases_org_id_id UNIQUE (org_id, id), 
	CONSTRAINT ck_office_aliases_kind CHECK (kind IN ('former_name', 'also_known_as', 'clinic_name')), 
	CONSTRAINT fk_office_aliases_org_id FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT ck_office_aliases_alias CHECK (alias = btrim(alias) AND alias <> '')
)
;;
CREATE UNIQUE INDEX uq_office_aliases_org_office_alias ON office_aliases (org_id, office_id, lower(alias))
;;
CREATE TABLE office_providers (
	org_id VARCHAR NOT NULL, 
	office_id INTEGER NOT NULL, 
	provider_id INTEGER NOT NULL, 
	source_url VARCHAR NOT NULL, 
	source_class VARCHAR NOT NULL, 
	retrieved_at TIMESTAMP WITH TIME ZONE, 
	verified_at TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (org_id, office_id, provider_id), 
	CONSTRAINT fk_office_providers_office_id FOREIGN KEY(org_id, office_id) REFERENCES offices (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_office_providers_provider_id FOREIGN KEY(org_id, provider_id) REFERENCES providers (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT ck_office_providers_source_class CHECK (source_class = '' OR source_class IN ('official-site', 'health-system', 'government', 'org-social', 'news', 'business-record')), 
	CONSTRAINT fk_office_providers_org_id FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT ck_office_providers_source_url CHECK (source_url = '' OR source_url ~ '^https?://')
)
;;
CREATE INDEX ix_office_providers_org_provider ON office_providers (org_id, provider_id)
;;
CREATE TABLE office_tags (
	org_id VARCHAR NOT NULL, 
	office_id INTEGER NOT NULL, 
	tag_id INTEGER NOT NULL, 
	source_url VARCHAR NOT NULL, 
	source_class VARCHAR NOT NULL, 
	retrieved_at TIMESTAMP WITH TIME ZONE, 
	verified_at TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (org_id, office_id, tag_id), 
	CONSTRAINT fk_office_tags_office_id FOREIGN KEY(org_id, office_id) REFERENCES offices (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_office_tags_tag_id FOREIGN KEY(org_id, tag_id) REFERENCES tags (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT ck_office_tags_source_class CHECK (source_class = '' OR source_class IN ('official-site', 'health-system', 'government', 'org-social', 'news', 'business-record')), 
	CONSTRAINT fk_office_tags_org_id FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT ck_office_tags_source_url CHECK (source_url = '' OR source_url ~ '^https?://')
)
;;
CREATE INDEX ix_office_tags_org_tag ON office_tags (org_id, tag_id)
;;
CREATE TABLE contact_lines (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	office_id INTEGER, 
	practice_id INTEGER, 
	label VARCHAR NOT NULL, 
	phone VARCHAR NOT NULL, 
	fax VARCHAR NOT NULL, 
	tag_id INTEGER, 
	source_url VARCHAR NOT NULL, 
	source_class VARCHAR NOT NULL, 
	retrieved_at TIMESTAMP WITH TIME ZONE, 
	verified_at TIMESTAMP WITH TIME ZONE, 
	core_source_id INTEGER, 
	touched_at TIMESTAMP WITH TIME ZONE, 
	touched_fields JSONB DEFAULT '{}' NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_contact_lines_office_id FOREIGN KEY(org_id, office_id) REFERENCES offices (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_contact_lines_practice_id FOREIGN KEY(org_id, practice_id) REFERENCES practices (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_contact_lines_tag_id FOREIGN KEY(org_id, tag_id) REFERENCES tags (org_id, id), 
	CONSTRAINT ck_contact_lines_one_subject CHECK ((office_id IS NULL) <> (practice_id IS NULL)), 
	CONSTRAINT ck_contact_lines_has_number CHECK (phone <> '' OR fax <> ''), 
	CONSTRAINT ck_contact_lines_source_class CHECK (source_class = '' OR source_class IN ('official-site', 'health-system', 'government', 'org-social', 'news', 'business-record')), 
	CONSTRAINT fk_contact_lines_org_id FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT ck_contact_lines_label CHECK (label = btrim(label) AND label <> ''), 
	CONSTRAINT ck_contact_lines_touched_fields CHECK (jsonb_typeof(touched_fields) = 'object'), 
	CONSTRAINT ck_contact_lines_source_url CHECK (source_url = '' OR source_url ~ '^https?://')
)
;;
CREATE INDEX ix_contact_lines_org_practice ON contact_lines (org_id, practice_id)
;;
CREATE UNIQUE INDEX uq_contact_lines_org_core_source ON contact_lines (org_id, core_source_id) WHERE core_source_id IS NOT NULL
;;
CREATE INDEX ix_contact_lines_org_tag ON contact_lines (org_id, tag_id)
;;
CREATE INDEX ix_contact_lines_org_office ON contact_lines (org_id, office_id)
;;
CREATE UNIQUE INDEX uq_contact_lines_identity ON contact_lines (org_id, coalesce(office_id, 0), coalesce(practice_id, 0), lower(label))
;;
CREATE TABLE directory_sources (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	group_id INTEGER, 
	practice_id INTEGER, 
	facility_id INTEGER, 
	provider_id INTEGER, 
	office_id INTEGER, 
	field VARCHAR NOT NULL, 
	value TEXT NOT NULL, 
	source_url VARCHAR NOT NULL, 
	source_title VARCHAR NOT NULL, 
	source_class VARCHAR NOT NULL, 
	page_kind VARCHAR NOT NULL, 
	matched_on TEXT NOT NULL, 
	published_on DATE, 
	retrieved_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	recorded_by VARCHAR NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_directory_sources_group_id FOREIGN KEY(org_id, group_id) REFERENCES directory_groups (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_directory_sources_practice_id FOREIGN KEY(org_id, practice_id) REFERENCES practices (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_directory_sources_facility_id FOREIGN KEY(org_id, facility_id) REFERENCES facilities (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_directory_sources_provider_id FOREIGN KEY(org_id, provider_id) REFERENCES providers (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_directory_sources_office_id FOREIGN KEY(org_id, office_id) REFERENCES offices (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT ck_directory_sources_one_subject CHECK ((CASE WHEN group_id IS NULL THEN 0 ELSE 1 END) + (CASE WHEN practice_id IS NULL THEN 0 ELSE 1 END) + (CASE WHEN facility_id IS NULL THEN 0 ELSE 1 END) + (CASE WHEN provider_id IS NULL THEN 0 ELSE 1 END) + (CASE WHEN office_id IS NULL THEN 0 ELSE 1 END) = 1), 
	CONSTRAINT ck_directory_sources_class CHECK (source_class IN ('official-site', 'health-system', 'government', 'org-social', 'news', 'business-record')), 
	CONSTRAINT ck_directory_sources_page_kind CHECK (page_kind IN ('', 'location', 'locations_list', 'system_directory', 'provider_bio', 'homepage', 'contact_form', 'social', 'news', 'business_record', 'registry')), 
	CONSTRAINT fk_directory_sources_org_id FOREIGN KEY(org_id) REFERENCES organizations (id), 
	CONSTRAINT ck_directory_sources_field CHECK (field = btrim(field) AND field <> ''), 
	CONSTRAINT ck_directory_sources_url CHECK (source_url ~ '^https?://')
)
;;
CREATE INDEX ix_directory_sources_org_practice ON directory_sources (org_id, practice_id)
;;
CREATE INDEX ix_directory_sources_org_office ON directory_sources (org_id, office_id)
;;
CREATE INDEX ix_directory_sources_org_facility ON directory_sources (org_id, facility_id)
;;
CREATE INDEX ix_directory_sources_org_group ON directory_sources (org_id, group_id)
;;
CREATE INDEX ix_directory_sources_org_provider ON directory_sources (org_id, provider_id)
;;
CREATE TABLE age_ranges (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	office_id INTEGER, 
	provider_id INTEGER, 
	min_age_months INTEGER NOT NULL, 
	under_age_months INTEGER, 
	tag_id INTEGER, 
	source_url VARCHAR NOT NULL, 
	source_class VARCHAR NOT NULL, 
	origin VARCHAR NOT NULL, 
	retrieved_at TIMESTAMP WITH TIME ZONE, 
	verified_at TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_age_ranges_office_id FOREIGN KEY(org_id, office_id) REFERENCES offices (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_age_ranges_provider_id FOREIGN KEY(org_id, provider_id) REFERENCES providers (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT fk_age_ranges_tag_id FOREIGN KEY(org_id, tag_id) REFERENCES tags (org_id, id), 
	CONSTRAINT ck_age_ranges_one_subject CHECK ((office_id IS NULL) <> (provider_id IS NULL)), 
	CONSTRAINT ck_age_ranges_min CHECK (min_age_months >= 0 AND min_age_months < 1440), 
	CONSTRAINT ck_age_ranges_under CHECK (under_age_months IS NULL OR (under_age_months > min_age_months AND under_age_months < 1440)), 
	CONSTRAINT ck_age_ranges_whole_years CHECK ((min_age_months < 24 OR min_age_months % 12 = 0) AND (under_age_months IS NULL OR under_age_months <= 24 OR under_age_months % 12 = 0)), 
	CONSTRAINT ck_age_ranges_source_class CHECK (source_class = '' OR source_class IN ('official-site', 'health-system', 'government', 'org-social', 'news', 'business-record')), 
	CONSTRAINT ck_age_ranges_origin CHECK (origin IN ('', 'clinic_notes', 'clinic_pedi_mark') AND (origin = '' OR (source_url = '' AND source_class = '' AND tag_id IS NULL AND office_id IS NOT NULL))), 
	CONSTRAINT fk_age_ranges_org_id FOREIGN KEY(org_id) REFERENCES organizations (id)
)
;;
CREATE INDEX ix_age_ranges_org_tag ON age_ranges (org_id, tag_id)
;;
CREATE INDEX ix_age_ranges_org_office ON age_ranges (org_id, office_id)
;;
CREATE UNIQUE INDEX uq_age_ranges_identity ON age_ranges (org_id, coalesce(office_id, 0), coalesce(provider_id, 0), coalesce(tag_id, 0), min_age_months)
;;
CREATE INDEX ix_age_ranges_org_provider ON age_ranges (org_id, provider_id)
;;
CREATE TABLE office_scheduled_closures (
	office_id INTEGER NOT NULL, 
	org_id VARCHAR NOT NULL, 
	effective_on DATE NOT NULL, 
	change_request_id VARCHAR, 
	approved_by_id VARCHAR, 
	approved_at TIMESTAMP WITH TIME ZONE, 
	PRIMARY KEY (office_id), 
	FOREIGN KEY(office_id) REFERENCES offices (id) ON DELETE CASCADE, 
	FOREIGN KEY(org_id) REFERENCES organizations (id), 
	FOREIGN KEY(change_request_id) REFERENCES change_requests (id) ON DELETE SET NULL, 
	FOREIGN KEY(approved_by_id) REFERENCES users (id) ON DELETE SET NULL
)
;;
CREATE INDEX ix_office_scheduled_closures_effective_on ON office_scheduled_closures (effective_on)
;;
CREATE INDEX ix_office_scheduled_closures_change_request_id ON office_scheduled_closures (change_request_id)
;;
CREATE INDEX ix_office_scheduled_closures_org_id ON office_scheduled_closures (org_id)
;;
CREATE INDEX ix_office_scheduled_closures_approved_by_id ON office_scheduled_closures (approved_by_id)
;;
CREATE TABLE insurance_status_sources (
	id SERIAL NOT NULL, 
	org_id VARCHAR NOT NULL, 
	office_id INTEGER NOT NULL, 
	plan_id INTEGER NOT NULL, 
	source_class VARCHAR NOT NULL, 
	source_url VARCHAR NOT NULL, 
	quote TEXT NOT NULL, 
	fetched_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	batch_id VARCHAR NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_insurance_status_sources_status FOREIGN KEY(office_id, plan_id) REFERENCES office_insurance_status (office_id, plan_id) ON DELETE RESTRICT, 
	FOREIGN KEY(org_id) REFERENCES organizations (id), 
	FOREIGN KEY(office_id) REFERENCES offices (id), 
	FOREIGN KEY(plan_id) REFERENCES insurance_plans (id)
)
;;
CREATE INDEX ix_insurance_status_sources_plan ON insurance_status_sources (plan_id)
;;
CREATE INDEX ix_insurance_status_sources_org ON insurance_status_sources (org_id)
;;
CREATE INDEX ix_insurance_status_sources_batch ON insurance_status_sources (batch_id)
;;
CREATE INDEX ix_insurance_status_sources_office_plan ON insurance_status_sources (office_id, plan_id)
;;
CREATE TABLE geocode_cache (
	key TEXT NOT NULL, 
	lat FLOAT, 
	lon FLOAT, 
	match_status TEXT NOT NULL, 
	match_reason TEXT DEFAULT '' NOT NULL, 
	matched_line TEXT DEFAULT '' NOT NULL, 
	checked_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (key), 
	CONSTRAINT ck_geocode_cache_status CHECK (match_status IN ('matched', 'no_match', 'rejected')), 
	CONSTRAINT ck_geocode_cache_point CHECK ((lat IS NULL) = (lon IS NULL) AND (lat IS NULL OR (lat >= -90 AND lat <= 90 AND lon >= -180 AND lon <= 180))), 
	CONSTRAINT ck_geocode_cache_matched_has_point CHECK (match_status <> 'matched' OR lat IS NOT NULL)
)
;;
CREATE TABLE town_centers (
	geoid TEXT NOT NULL, 
	state TEXT NOT NULL, 
	name TEXT NOT NULL, 
	lat FLOAT NOT NULL, 
	lon FLOAT NOT NULL, 
	PRIMARY KEY (geoid), 
	CONSTRAINT ck_town_centers_lat CHECK (lat >= -90 AND lat <= 90), 
	CONSTRAINT ck_town_centers_lon CHECK (lon >= -180 AND lon <= 180)
)
;;
CREATE INDEX ix_town_centers_state_name ON town_centers (state, name)
;;
ALTER TABLE schema_migrations ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE geo_counties ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE geo_reference ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE insurance_nodes ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE insurer_reference ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE organizations ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE core_matches ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE custom_columns ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE directory_audit ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE directory_groups ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE geo_towns ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE insurance_plans ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE location_mappings ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE regions ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE specialties ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE text_flags ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE users ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE admin_actions ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE geo_places ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE group_aliases ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE notifications ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE practices ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE providers ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE saved_filters ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE snapshots ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE subspecialties ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE support_tickets ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE teams ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE towns ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE usage_events ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE user_sessions ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE facilities ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE practice_specialties ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE provider_licenses ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE provider_specialties ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE region_towns ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE subspecialty_specialties ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE tags ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE team_members ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE ticket_events ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE ticket_messages ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE ticket_routes ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE vendor_requests ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE facility_tags ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE group_tags ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE offices ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE practice_tags ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE provider_affiliations ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE provider_tags ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE age_ranges ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE change_requests ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE contact_lines ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE directory_sources ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE office_aliases ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE office_closures ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE office_custom_values ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE office_insurance_node_answers ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE office_insurance_status ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE office_providers ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE office_specialties ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE office_subspecialties ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE office_tags ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE personal_notes ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE insurance_status_sources ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE office_scheduled_closures ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE geocode_cache ENABLE ROW LEVEL SECURITY
;;
ALTER TABLE town_centers ENABLE ROW LEVEL SECURITY
;;
DO $$
DECLARE
    r text;
BEGIN
    FOREACH r IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA public FROM %I', r);
            EXECUTE format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM %I', r);
        END IF;
    END LOOP;
END
$$
;;
