-- Additive migration. Run explicitly against the selected demo database once.
-- Original UTF-8 text is immutable. Hash is informational, never global dedup authorization.
CREATE TABLE material_task (
 id CHAR(36) NOT NULL PRIMARY KEY,
 owner VARCHAR(100) NOT NULL,
 request_key VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
 request_digest CHAR(64) NOT NULL,
 title VARCHAR(200) NOT NULL,
 content TEXT NOT NULL,
 content_sha256 CHAR(64) NOT NULL,
 state VARCHAR(20) NOT NULL DEFAULT 'UPLOADED',
 version BIGINT NOT NULL DEFAULT 0,
 draft_json TEXT NULL,
 validation_json TEXT NULL,
 employment_snapshot BIGINT NULL,
 submit_key VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL,
 submit_version BIGINT NULL,
 transfer_id BIGINT NULL UNIQUE,
 created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
 updated_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
 UNIQUE KEY material_request (owner, request_key),
 KEY material_owner (owner, created_at),
 FOREIGN KEY (owner) REFERENCES app_user(username),
 FOREIGN KEY (transfer_id) REFERENCES transfer_request(id),
 CHECK (state IN ('UPLOADED','DRAFT','BLOCKED','READY','SUBMITTED'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
