-- Apply only once to a backed-up dedicated demo database which already has employment_record.
CREATE TABLE employment_evidence (
    id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    employment_record_id BIGINT NOT NULL,
    title VARCHAR(200) NOT NULL,
    content TEXT NOT NULL,
    recorded_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    FOREIGN KEY (employment_record_id) REFERENCES employment_record(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
