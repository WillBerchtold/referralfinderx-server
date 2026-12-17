-- Revision 0005_office_place_suggestions (postgresql). Frozen: never edit; a later change is a new revision.
ALTER TABLE office_points ADD COLUMN suggest_address VARCHAR DEFAULT '' NOT NULL
;;
ALTER TABLE office_points ADD COLUMN suggest_lat FLOAT
;;
ALTER TABLE office_points ADD COLUMN suggest_lon FLOAT
;;
ALTER TABLE office_points ADD COLUMN check_place BOOLEAN DEFAULT false NOT NULL
;;
ALTER TABLE office_points ADD COLUMN undo_state JSON
;;
ALTER TABLE office_points DROP CONSTRAINT ck_office_points_reason
;;
ALTER TABLE office_points ADD CONSTRAINT ck_office_points_reason CHECK (reason IN ('', 'no_street', 'po_box', 'no_state', 'no_town', 'no_match', 'tie', 'disagrees', 'zip_differs', 'removed'))
;;
ALTER TABLE office_points ADD CONSTRAINT ck_office_points_suggest_pair CHECK ((suggest_lat IS NULL) = (suggest_lon IS NULL))
;;
