-- Revision 0006_office_point_unreadable (postgresql). Frozen: never edit; a later change is a new revision.
ALTER TABLE office_points DROP CONSTRAINT ck_office_points_reason
;;
ALTER TABLE office_points ADD CONSTRAINT ck_office_points_reason CHECK (reason IN ('', 'no_street', 'po_box', 'no_state', 'no_town', 'no_match', 'tie', 'disagrees', 'zip_differs', 'removed', 'unreadable'))
;;
