-- Optional additive migration after 007; independent review does not alter employment facts.
CREATE TABLE archive_change_review (
 id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
 report_id BIGINT NOT NULL,
 decision VARCHAR(24) NOT NULL,
 rationale VARCHAR(1000) NOT NULL,
 reviewed_by VARCHAR(100) NOT NULL,
 reviewed_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
 UNIQUE KEY one_review_per_report (report_id),
 FOREIGN KEY (report_id) REFERENCES archive_change_report(id),
 CHECK (decision IN ('SUPPORTED','INSUFFICIENT','CONFLICT'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
