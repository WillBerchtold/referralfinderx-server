-- Revision 0004_office_points (sqlite). Frozen: never edit; a later change is a new revision.
CREATE TABLE office_points (
	office_id INTEGER NOT NULL, 
	org_id VARCHAR NOT NULL, 
	status VARCHAR NOT NULL, 
	source VARCHAR NOT NULL, 
	reason VARCHAR NOT NULL, 
	address_key VARCHAR NOT NULL, 
	attempts INTEGER NOT NULL, 
	next_try_at DATETIME, 
	claim VARCHAR, 
	claimed_until DATETIME, 
	updated_at DATETIME DEFAULT CURRENT_TIMESTAMP, 
	PRIMARY KEY (office_id), 
	CONSTRAINT fk_office_points_office_id FOREIGN KEY(org_id, office_id) REFERENCES offices (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT ck_office_points_status CHECK (status IN ('placed', 'waiting', 'unplaced')), 
	CONSTRAINT ck_office_points_source CHECK (source IN ('', 'directory', 'census', 'person')), 
	CONSTRAINT ck_office_points_reason CHECK (reason IN ('', 'no_street', 'po_box', 'no_state', 'no_town', 'no_match', 'tie', 'disagrees')), 
	CONSTRAINT ck_office_points_placed_source CHECK (status <> 'placed' OR source <> ''), 
	CONSTRAINT ck_office_points_reason_unplaced CHECK (status = 'unplaced' OR reason = ''), 
	CONSTRAINT fk_office_points_org_id FOREIGN KEY(org_id) REFERENCES organizations (id)
)
;;
CREATE INDEX ix_office_points_claim ON office_points (claim)
;;
CREATE INDEX ix_office_points_org_status ON office_points (org_id, status)
;;
CREATE UNIQUE INDEX uq_office_points_org_office ON office_points (org_id, office_id)
;;
CREATE TABLE map_lookups (
	org_id VARCHAR NOT NULL, 
	lookups_on BOOLEAN DEFAULT 'false' NOT NULL, 
	switched_at DATETIME, 
	switched_by_id VARCHAR, 
	problem VARCHAR DEFAULT '' NOT NULL, 
	retry_at DATETIME, 
	last_sent_at DATETIME, 
	PRIMARY KEY (org_id), 
	CONSTRAINT ck_map_lookups_problem CHECK (problem IN ('', 'unreachable', 'busy', 'refused', 'bad_answer', 'partial')), 
	CONSTRAINT fk_map_lookups_org_id FOREIGN KEY(org_id) REFERENCES organizations (id) ON DELETE CASCADE, 
	CONSTRAINT fk_map_lookups_switched_by_id FOREIGN KEY(switched_by_id) REFERENCES users (id) ON DELETE SET NULL
)
;;
CREATE INDEX ix_map_lookups_switched_by_id ON map_lookups (switched_by_id)
;;
