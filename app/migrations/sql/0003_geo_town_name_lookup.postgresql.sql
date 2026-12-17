-- Revision 0003_geo_town_name_lookup (postgresql). Frozen: never edit; a later change is a new revision.
CREATE INDEX ix_geo_towns_lower_name ON geo_towns (lower(name))
;;
CREATE INDEX ix_geo_towns_lower_label ON geo_towns (lower(label))
;;
