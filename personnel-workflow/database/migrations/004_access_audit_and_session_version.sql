-- Run only once against a backed-up dedicated demonstration database.
-- MySQL DDL may auto-commit: inspect the schema before retrying a partial migration.
ALTER TABLE app_user ADD COLUMN auth_version BIGINT NOT NULL DEFAULT 0;
CREATE TABLE access_audit (
    id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    actor VARCHAR(100) NOT NULL,
    action VARCHAR(32) NOT NULL,
    target_employee_id BIGINT NULL,
    decision VARCHAR(8) NOT NULL,
    recorded_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    KEY audit_recorded (recorded_at, id),
    CHECK (decision IN ('ALLOW','DENY'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
