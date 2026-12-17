-- Revision 0002_sign_in_setup_links (sqlite). Frozen: never edit; a later change is a new revision.
CREATE TABLE sign_in_setup_links (
	id VARCHAR NOT NULL, 
	user_id VARCHAR NOT NULL, 
	org_id VARCHAR NOT NULL, 
	code_hash VARCHAR NOT NULL, 
	address VARCHAR NOT NULL, 
	issued_by_id VARCHAR, 
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, 
	expires_at DATETIME NOT NULL, 
	used_at DATETIME, 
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
