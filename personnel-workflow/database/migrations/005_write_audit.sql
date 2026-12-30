-- Successful mutations: written in the same transaction as the business change.
CREATE TABLE write_audit (
    id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    actor VARCHAR(100) NOT NULL,
    action VARCHAR(40) NOT NULL,
    target_type VARCHAR(32) NOT NULL,
    target_id VARCHAR(100) NOT NULL,
    recorded_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    KEY write_audit_recorded (recorded_at, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
