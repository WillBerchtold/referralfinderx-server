-- Revision 0002_sign_in_setup_links (postgresql). Frozen: never edit; a later change is a new revision.
CREATE TABLE sign_in_setup_links (
	id VARCHAR NOT NULL, 
	user_id VARCHAR NOT NULL, 
	org_id VARCHAR NOT NULL, 
	code_hash VARCHAR NOT NULL, 
	address VARCHAR NOT NULL, 
	issued_by_id VARCHAR, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	expires_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	used_at TIMESTAMP WITH TIME ZONE, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE, 
	FOREIGN KEY(org_id) REFERENCES organizations (id) ON DELETE CASCADE, 
	UNIQUE (code_hash), 
	FOREIGN KEY(issued_by_id) REFERENCES users (id) ON DELETE SET NULL
)
;;
CREATE INDEX ix_sign_in_setup_links_issued_by_id ON sign_in_setup_links (issued_by_id)
;;
CREATE INDEX ix_sign_in_setup_links_org_id ON sign_in_setup_links (org_id)
;;
CREATE INDEX ix_sign_in_setup_links_user_id ON sign_in_setup_links (user_id)
;;
ALTER TABLE sign_in_setup_links ENABLE ROW LEVEL SECURITY
;;
DO $$
DECLARE
    r text;
BEGIN
    FOREACH r IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            EXECUTE format('REVOKE ALL ON TABLE sign_in_setup_links FROM %I', r);
        END IF;
    END LOOP;
END
$$
;;
