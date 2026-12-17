-- Revision 0006_office_point_unreadable (sqlite). Frozen: never edit; a later change is a new revision.
CREATE TABLE office_points_new (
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
	suggest_address VARCHAR DEFAULT '' NOT NULL, 
	suggest_lat FLOAT, 
	suggest_lon FLOAT, 
	check_place BOOLEAN DEFAULT false NOT NULL, 
	undo_state JSON, 
	PRIMARY KEY (office_id), 
	CONSTRAINT fk_office_points_office_id FOREIGN KEY(org_id, office_id) REFERENCES offices (org_id, id) ON DELETE CASCADE, 
	CONSTRAINT ck_office_points_status CHECK (status IN ('placed', 'waiting', 'unplaced')), 
	CONSTRAINT ck_office_points_source CHECK (source IN ('', 'directory', 'census', 'person')), 
	CONSTRAINT ck_office_points_reason CHECK (reason IN ('', 'no_street', 'po_box', 'no_state', 'no_town', 'no_match', 'tie', 'disagrees', 'zip_differs', 'removed', 'unreadable')), 
	CONSTRAINT ck_office_points_placed_source CHECK (status <> 'placed' OR source <> ''), 
	CONSTRAINT ck_office_points_reason_unplaced CHECK (status = 'unplaced' OR reason = ''), 
	CONSTRAINT ck_office_points_suggest_pair CHECK ((suggest_lat IS NULL) = (suggest_lon IS NULL)), 
	CONSTRAINT fk_office_points_org_id FOREIGN KEY(org_id) REFERENCES organizations (id)
)
;;
INSERT INTO office_points_new (office_id, org_id, status, source, reason, address_key, attempts, next_try_at, claim, claimed_until, updated_at, suggest_address, suggest_lat, suggest_lon, check_place, undo_state) SELECT office_id, org_id, status, source, reason, address_key, attempts, next_try_at, claim, claimed_until, updated_at, suggest_address, suggest_lat, suggest_lon, check_place, undo_state FROM office_points
;;
DROP TABLE office_points
;;
ALTER TABLE office_points_new RENAME TO office_points
;;
CREATE INDEX ix_office_points_claim ON office_points (claim)
;;
CREATE INDEX ix_office_points_org_status ON office_points (org_id, status)
;;
CREATE UNIQUE INDEX uq_office_points_org_office ON office_points (org_id, office_id)
;;
